# Shared by the deploy scripts; sourced, not run. Operator guide: docs/DEPLOY.md
# shellcheck shell=bash
set -euo pipefail

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# As root, backups and upgrade state would land in /root, out of sight of the
# next run and of the nightly backup.
[ "$(id -u)" != 0 ] || die "do not run this as root or with sudo; run it as the user that owns this directory."
if ! docker_error="$(docker info 2>&1 >/dev/null </dev/null)"; then
  case "$docker_error" in
    *"ermission denied"*) die "this user may not use Docker. Run
  sudo usermod -aG docker $(id -un)
then log out and in again (leave tmux too), and check with: docker ps" ;;
    *) die "Docker does not answer: $docker_error
Check it with: sudo systemctl status docker" ;;
  esac
fi

# Ctrl-C, a lost connection and a kill end a script through its EXIT handler,
# which says what state things are in.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# VOXA_ROOT: the installed copy of the nightly backup runs from another place.
ROOT="${VOXA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$ROOT"

ENV_FILE="$ROOT/.env"
BACKUP_DIR="${BACKUP_DIR:-$HOME/voxa-backups}"
STATE="${VOXA_UPGRADE_DIR:-$HOME/voxa-first-upgrade}" # deploy/first_upgrade.sh
# Fixed in docker-compose.yml. The user is the database superuser.
DB_USER=voiceos
DB_NAME=voiceos

# EXIT handlers start with this: neither a second Ctrl-C nor a closed terminal
# may stop them half way.
shield() {
  trap '' HUP INT TERM PIPE
  set +e
  # The signal came before `unbroken` could note the process: ask the shell. If
  # it came before the start, this is an older one, which has ended.
  [ "${STOPPING:-}" != starting ] || { set +u; STOPPING="$!"; set -u; }
  [ -n "${STOPPING:-}" ] && kill -0 "$STOPPING" 2>/dev/null || return 0
  tell "Interrupted while a service was stopping. Waiting for that to end: the worker lets running calls end first, up to 16 minutes. Ctrl-C is ignored until then."
  local limit="${VOXA_STOP_LIMIT:-1020}" start=$SECONDS
  while kill -0 "$STOPPING" 2>/dev/null; do
    if [ "$((SECONDS - start))" -ge "$limit" ]; then
      kill -KILL -- "-$STOPPING"
      STUCK=1
      tell "Docker did not finish the stop within $((limit / 60)) minutes, so CALLS MAY BE DOWN. Nothing more was done. Look at 'docker ps'; if that hangs too: sudo systemctl restart docker. Then:"
      return 0
    fi
    sleep 1
  done
}
# Says it on the terminal and, because that may be gone, in a file too.
REPORT="$BACKUP_DIR/last-failure.log"
tell() {
  if [ -z "${REPORTING:-}" ]; then
    REPORTING=1
    umask 077
    mkdir -p "$BACKUP_DIR"
    echo "--- $(date -u +%Y-%m-%dT%H:%M:%SZ) ${0##*/}" >> "$REPORT"
  fi
  echo "$*" >> "$REPORT"
  echo "$*" >&2 || true
}

# The value of a key in .env, without sourcing the file (it is not a script).
env_get() {
  [ -f "$ENV_FILE" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" | tail -n 1 |
    sed -e 's/[[:space:]]*$//' -e "s/^'\(.*\)'\$/\1/" -e 's/^"\(.*\)"$/\1/'
}

# The name Compose gives this directory; containers and volumes carry it.
PROJECT="${COMPOSE_PROJECT_NAME:-$(env_get COMPOSE_PROJECT_NAME)}"
PROJECT="${PROJECT:-$(basename "$ROOT" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9_-')}"
export COMPOSE_PROJECT_NAME="$PROJECT"
NEW_VOLUME="${PROJECT}_voxa-pgdata"
OLD_VOLUME="${PROJECT}_voiceos-pgdata"

# Every command goes through one function, so nothing can run against the
# development file or a leftover docker-compose.override.yml by accident.
# Commands that read no input get </dev/null: compose would eat the operator's
# answers to the questions below.
compose() { docker compose -f docker-compose.yml -f docker-compose.prod.yml "$@"; }

# confirm WORD QUESTION: continues only if the operator types WORD.
confirm() {
  local answer=""
  printf '\n%s\nType "%s" to continue: ' "$2" "$1"
  read -r answer || true
  [ "$answer" = "$1" ] || die "not confirmed; stopped here."
}

# One deploy, restore or backup at a time. `take_lock wait` queues up to two
# hours (the nightly backup). Scripts started by a script share its lock.
take_lock() {
  [ -z "${VOXA_LOCKED:-}" ] || return 0
  umask 077
  mkdir -p "$BACKUP_DIR"
  exec 9> "$BACKUP_DIR/.lock"
  if [ "${1:-}" = wait ]; then flock -w 7200 9; else flock -n 9; fi ||
    die "another deploy, restore or backup is running."
  export VOXA_LOCKED=1
}

# need_space DIRECTORY MEGABYTES PURPOSE
need_space() {
  local free
  free="$(df -Pk "$1" | awk 'NR == 2 {print int($4 / 1024)}')"
  [ "$free" -ge "$2" ] || die "$3 needs about $2 MB in $1, but only $free MB are free."
}

docker_dir() {
  local dir
  dir="$(docker info -f '{{.DockerRootDir}}' 2>/dev/null </dev/null)" || true
  if [ -n "$dir" ] && df -Pk "$dir" >/dev/null 2>&1; then echo "$dir"; else echo /; fi
}

# --- containers and the database -------------------------------------------

containers() { docker ps "$@" --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" </dev/null; }
container_of() { containers -q --filter "label=com.docker.compose.service=$1"; }
pg_volume_of() {
  docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$1" </dev/null
}
volume_exists() { docker volume inspect "$1" >/dev/null 2>&1 </dev/null; }

# Refuses while this server still runs the first deployment. Starting the
# production Postgres then would replace the live one with an empty database.
require_production_database() {
  local id
  if [ -e "$STATE/snapshot.done" ] && [ ! -e "$STATE/cutover.done" ]; then
    die "the first upgrade is not finished: the old setup is still the live one. Go on with deploy/first_upgrade.sh."
  fi
  for id in $(containers -aq --filter "label=com.docker.compose.service=postgres"); do
    [ "$(pg_volume_of "$id")" = "$NEW_VOLUME" ] || die \
      "the Postgres of this server does not use the volume $NEW_VOLUME: it is the old setup. Use deploy/first_upgrade.sh."
  done
  if volume_exists "$OLD_VOLUME" && ! volume_exists "$NEW_VOLUME"; then
    die "this server has only the old database volume, $OLD_VOLUME. Use deploy/first_upgrade.sh."
  fi
}

# A command in the running Postgres, found by its labels: this works whatever
# compose files are checked out, and for the old setup too.
pg_exec() {
  local id
  id="$(container_of postgres)"
  [ -n "$id" ] || die "the postgres container of project $COMPOSE_PROJECT_NAME is not running."
  docker exec -i "$id" "$@"
}

# SQL as superuser: psql_db DATABASE [psql arguments]
psql_db() {
  local db="$1"
  shift
  pg_exec psql -X -q -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$db" "$@"
}

schema_revision() {
  [ -n "$(psql_db "$DB_NAME" -At -c "SELECT to_regclass('public.alembic_version')" </dev/null)" ] || return 0
  psql_db "$DB_NAME" -At -c "SELECT version_num FROM alembic_version" </dev/null
}

# Table names and exact row counts, to compare two databases.
ROW_COUNTS="SELECT c.relname, (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM %I.%I', 'public', c.relname), false, true, '')))[1]
FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' ORDER BY 1"

# Reads every block. `pg_restore --list` would accept a truncated file.
dump_is_readable() { [ -s "$1" ] && pg_exec nice -n 19 pg_restore -f /dev/null < "$1"; }

# dump_database FILE: nothing appears under FILE unless the dump is complete.
dump_database() {
  local file="$1" size
  umask 077
  mkdir -p "$(dirname "$file")"
  size="$(psql_db "$DB_NAME" -At -c "SELECT pg_database_size(current_database()) / 1048576" </dev/null)"
  need_space "$(dirname "$file")" "$((${size:-0} + 200))" "a backup"
  if ! pg_exec nice -n 19 pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc </dev/null > "$file.partial"; then
    rm -f "$file.partial"
    die "pg_dump failed; no backup was made."
  fi
  if ! dump_is_readable "$file.partial"; then
    rm -f "$file.partial"
    die "the new dump cannot be read back; no backup was made."
  fi
  mv "$file.partial" "$file"
}

# Passwords come from the URLs in .env, so that the two cannot disagree. They
# travel on stdin: an argument would show up in the process list.
set_role_passwords() {
  local app owner pattern='^postgresql\+asyncpg://ROLE:([A-Za-z0-9_-]{16,})@postgres:5432/'"$DB_NAME"'$'
  [[ "$(env_get DATABASE_URL)" =~ ${pattern/ROLE/voxa_app} ]] ||
    die "DATABASE_URL in .env must be postgresql+asyncpg://voxa_app:<password>@postgres:5432/$DB_NAME"
  app="${BASH_REMATCH[1]}"
  [[ "$(env_get MIGRATE_DATABASE_URL)" =~ ${pattern/ROLE/voxa_owner} ]] ||
    die "MIGRATE_DATABASE_URL in .env must be postgresql+asyncpg://voxa_owner:<password>@postgres:5432/$DB_NAME"
  owner="${BASH_REMATCH[1]}"
  psql_db "$DB_NAME" <<SQL
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
ALTER ROLE voxa_app PASSWORD '$app';
ALTER ROLE voxa_owner PASSWORD '$owner';
SQL
}

bootstrap_roles() { psql_db "${1:-$DB_NAME}" < scripts/db/bootstrap_roles.sql; }

migrate() { compose run --rm -T migrate "$@" </dev/null; }

# The same image with the superuser's URL, for checks that create a database.
migrate_as_superuser() {
  local url
  url="postgresql+asyncpg://$DB_USER:$(env_get POSTGRES_PASSWORD)@postgres:5432/$DB_NAME"
  DATABASE_URL="$url" MIGRATE_DATABASE_URL="$url" compose run --rm -T migrate "$@" </dev/null
}

# No call lasts longer than MAX_CALL_SECONDS (15 minutes). Older rows are left
# over from crashes and would block every deploy.
require_no_active_calls() {
  local count
  count="$(psql_db "$DB_NAME" -At -c "SELECT count(*) FROM calls WHERE status IN ('dialing', 'ringing', 'in_progress')
    AND updated_at > now() - interval '20 minutes'" </dev/null)"
  [ "${count:-0}" = 0 ] || die "$count call(s) are active. Building takes the CPU they need; try again when they are over."
}

# --- releases ----------------------------------------------------------------

# One line per deploy: release, schema revision before it, dump made before it.
RELEASE_LOG="$BACKUP_DIR/releases.tsv"
# Releases that passed the smoke test, and the schema revision each ran on.
GOOD_LOG="$BACKUP_DIR/good.tsv"

log_release() { printf '%s\t%s\t%s\n' "$1" "${2:--}" "${3:--}" >> "$RELEASE_LOG"; }

mark_good() {
  [ "$(tail -n 1 "$GOOD_LOG" 2>/dev/null | cut -f 1)" = "$1" ] ||
    printf '%s\t%s\n' "$1" "$(schema_revision)" >> "$GOOD_LOG"
}

# The newest release that worked and is not $1: "release<TAB>revision". The ""
# makes awk compare text: to it, 12e345678901 and 99e345678901 are equal numbers.
previous_good() { [ ! -f "$GOOD_LOG" ] || awk -F '\t' -v not="$1" '$1 "" != not {line = $0} END {if (line) print line}' "$GOOD_LOG"; }

# The newest dump with the schema revision $1.
dump_of_revision() { [ ! -f "$RELEASE_LOG" ] || awk -F '\t' -v rev="$1" '$2 "" == rev && $3 != "-" {file = $3} END {if (file) print file}' "$RELEASE_LOG"; }

# Records the release Compose should use. Replaces .env in one step, so that a
# crash cannot leave half a file; .env.backup is the version before.
set_release() {
  local tmp="$ENV_FILE.backup.new"
  (umask 077 && { grep -v '^VOXA_RELEASE=' "$ENV_FILE" || true; } > "$tmp" &&
    printf 'VOXA_RELEASE=%s\n' "$1" >> "$tmp" && cp "$ENV_FILE" "$ENV_FILE.backup.tmp")
  chmod 600 "$tmp" "$ENV_FILE.backup.tmp"
  mv "$ENV_FILE.backup.tmp" "$ENV_FILE.backup"
  mv "$tmp" "$ENV_FILE"
}

# The images and the files on disk must be the same commit.
current_release() {
  git diff --quiet HEAD -- || die "tracked files are modified; commit or discard them first."
  git rev-parse --short=12 HEAD
}

require_tenancy() {
  [ -f scripts/claim_default_workspace.py ] || die \
    "this release has no tenancy (W0-T). Deploying it would let every signed-in user see every workspace."
}

# prune_releases CURRENT BEFORE: frees disk after a good deploy. Keeps both, the
# release rollback.sh would return to and the dump it would need. BEFORE is what
# ran until now; it may never have been recorded as good.
prune_releases() {
  local current="$1" before="$2" previous revision dump tag name kept=0
  IFS=$'\t' read -r previous revision <<< "$(previous_good "$current")"
  dump="$(dump_of_revision "${revision:-none}")"
  for name in voxa-ai-app voxa-ai-dashboard; do
    for tag in $(docker image ls --format '{{.Tag}}' "$name" </dev/null | grep -E '^[0-9a-f]{12}$' || true); do
      [ "$tag" != "$current" ] && [ "$tag" != "$previous" ] && [ "$tag" != "$before" ] || continue
      docker image rm "$name:$tag" >/dev/null </dev/null && echo "deleted image $name:$tag" || true
    done
  done
  docker builder prune -f --filter until=168h >/dev/null </dev/null || true
  for name in $(ls -1r "$BACKUP_DIR" | grep -E '^pre-(deploy|restore)-[0-9TZ]+\.dump$' | sort -t - -k 3 -r || true); do
    kept=$((kept + 1))
    [ "$kept" -gt 5 ] && [ "$BACKUP_DIR/$name" != "$dump" ] || continue
    find "$BACKUP_DIR/$name" -mtime +30 -print -delete | sed 's/^/deleted dump: /'
  done
}

# --- starting and stopping ---------------------------------------------------

# unbroken COMMAND: a docker stop, in its own process group, so that a Ctrl-C
# reaches this script but not the stop; `shield` then waits for it. Docker
# finishes a stop that nobody waits for. Meanwhile the container counts as
# running, `compose up` leaves it alone, and it is gone moments later. And a
# second stop would make the worker quit at once, in the middle of its calls.
unbroken() {
  set -m
  STOPPING=starting
  "$@" </dev/null 9>&- & # without the lock, should it outlive this script
  STOPPING=$!
  set +m
  wait "$STOPPING"
  STOPPING=""
}

# The order matters: the worker asks the control plane for every call's plan, so
# it starts after it and stops before it. The scheduler dials, so it stops first
# and starts once a worker can take the call. The file says that calls are down: a
# container that is still waiting for its calls to end looks like a running one.
DOWN="$BACKUP_DIR/.calls-are-down"
stop_apps() {
  touch "$DOWN"
  say "Stopping the worker (waits up to 16 minutes for running calls to end)"
  unbroken compose stop scheduler
  unbroken compose stop worker
  unbroken compose stop control-plane dashboard
}

start_apps() {
  local service
  for service in control-plane worker scheduler dashboard caddy; do
    say "Starting $service"
    compose up -d --no-build --no-deps --wait --wait-timeout 180 "$service" </dev/null || {
      compose logs --tail 40 "$service" </dev/null >&2
      die "$service did not become healthy. Its last log lines are above."
    }
  done
  # A changed Caddyfile does not recreate the container.
  compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile </dev/null
  rm -f "$DOWN"
}

# restart_apps RELEASE, from an EXIT handler. In its own process group, because
# docker reacts to a Ctrl-C in the terminal even if this script ignores it.
restart_apps() {
  local status
  set -m
  (export VOXA_RELEASE="$1" && start_apps) >> "$REPORT" 2>&1 </dev/null &
  wait "$!"
  status=$?
  set +m
  return "$status"
}

start_postgres() { compose up -d --no-build --wait postgres </dev/null; }
