#!/usr/bin/env bash
# Move the first deployment (old compose file + override, plain Postgres, no
# sign-in) to the production stack. Run the steps in this order; docs/DEPLOY.md
# explains each one and what to check.
#
#   deploy/first_upgrade.sh snapshot OLD_COMMIT   save the old setup      (no downtime)
#   deploy/first_upgrade.sh build                 check .env, build       (no downtime)
#   deploy/first_upgrade.sh rehearse              upgrade a copy of the data (no downtime)
#   deploy/first_upgrade.sh cutover               stop calls, upgrade     (DOWNTIME starts)
#   deploy/first_upgrade.sh start                 start and check         (downtime ends)
#
#   deploy/first_upgrade.sh rollback              back to the old setup, from any step
#
# The old database volume and the old images are never changed or deleted. The
# new Postgres gets its own volume and the data is copied with dump and restore:
# the two images may use different C libraries, which sort text differently, and
# a shared data directory would then have corrupt indexes.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

STATE="${VOXA_UPGRADE_DIR:-$HOME/voxa-first-upgrade}"
LEGACY_REVISION=d8b1c05e7742
PROJECT="${COMPOSE_PROJECT_NAME:-$(basename "$ROOT" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9_-')}"
REHEARSAL="$PROJECT-rehearsal"
export COMPOSE_PROJECT_NAME="$PROJECT"

containers() { docker ps "$@" --filter "label=com.docker.compose.project=$PROJECT" </dev/null; }
container_of() { containers -q --filter "label=com.docker.compose.service=$1"; }
need() { [ -e "$STATE/$1" ] || die "run the '$2' step first."; }

# The old Postgres, reached directly: the new compose files do not describe it.
old_pg() {
  local id
  id="$(container_of postgres)"
  [ -n "$id" ] || die "the old postgres container of project $PROJECT is not running."
  docker exec -i "$id" "$@"
}
old_dump() { # FILE
  umask 077
  old_pg pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc </dev/null > "$1.partial" &&
    old_pg pg_restore -f /dev/null < "$1.partial" &&
    old_pg psql -X -At -U "$DB_USER" -d "$DB_NAME" -c "$ROW_COUNTS" </dev/null > "$1.rows" &&
    mv "$1.partial" "$1"
}
old_compose() {
  local files=(-f "$STATE/old/docker-compose.yml")
  [ ! -f "$STATE/old/docker-compose.override.yml" ] || files+=(-f "$STATE/old/docker-compose.override.yml")
  # COMPOSE_FILE and VOXA_RELEASE of the new setup must not leak in.
  env -u COMPOSE_FILE -u VOXA_RELEASE docker compose -p "$PROJECT" \
    --project-directory "$STATE/old" "${files[@]}" "$@"
}

snapshot() {
  local old="${1:-}" service image
  [ -n "$old" ] && git rev-parse -q --verify "$old^{commit}" >/dev/null ||
    die "name the commit that is deployed now: deploy/first_upgrade.sh snapshot <commit>"
  [ ! -e "$STATE" ] || die "$STATE exists already. Move it away to start over."
  [ -n "$(container_of postgres)" ] || die \
    "no running postgres container in compose project '$PROJECT'. Check 'docker compose ls' and set COMPOSE_PROJECT_NAME."
  umask 077
  mkdir -p "$STATE"

  say "Comparing the old Postgres with the new image (for information: the volume is not shared)"
  old_pg postgres --version </dev/null
  old_pg sh -c '. /etc/os-release; echo "$PRETTY_NAME, postgres uid $(id -u postgres)"' </dev/null
  old_pg psql -X -U "$DB_USER" -d "$DB_NAME" -c "SELECT datcollate, datcollversion AS created_with,
    pg_database_collation_actual_version(oid) AS running_with FROM pg_database WHERE datname = current_database()" </dev/null

  say "Saving the old files, settings and images"
  git worktree add --detach "$STATE/old" "$old" </dev/null
  cp -p .env "$STATE/old/.env"
  [ ! -f docker-compose.override.yml ] || cp -p docker-compose.override.yml "$STATE/old/"
  containers --format '{{.Label "com.docker.compose.service"}}' | sort -u > "$STATE/services"
  while read -r service; do
    image="$(docker inspect -f '{{.Config.Image}}' "$(container_of "$service" | head -n 1)" </dev/null)"
    docker tag "$(docker inspect -f '{{.Image}}' "$(container_of "$service" | head -n 1)" </dev/null)" \
      "voxa-rollback:$service" </dev/null
    printf '%s\t%s\n' "$service" "$image" >> "$STATE/images"
  done < "$STATE/services"
  old_compose config -q </dev/null || die "the saved old setup is not a valid compose project."

  say "Dumping the live database"
  old_dump "$STATE/snapshot.dump" || die "the dump failed or cannot be read back."
  touch "$STATE/snapshot.done"
  cat "$STATE/snapshot.dump.rows"
  say "Saved in $STATE. Running services: $(tr '\n' ' ' < "$STATE/services")"
  echo "Copy $STATE/snapshot.dump off this server. Keep MASTER_KEY (in $STATE/old/.env) in a password manager."
  [ ! -f docker-compose.override.yml ] || echo "Then: rm docker-compose.override.yml (a copy is in $STATE/old)"
}

build() {
  need snapshot.done snapshot
  require_tenancy
  VOXA_RELEASE="$(current_release)"
  export VOXA_RELEASE
  python3 deploy/preflight.py --first </dev/null
  [ "$(env_get MASTER_KEY)" = "$(ENV_FILE="$STATE/old/.env" env_get MASTER_KEY)" ] ||
    die "MASTER_KEY differs from the old .env: every stored provider key would become unreadable."
  say "Building $VOXA_RELEASE"
  compose build control-plane dashboard </dev/null
  compose pull --quiet caddy postgres </dev/null
  echo "$VOXA_RELEASE" > "$STATE/built"
}

# prepare_database DUMP: everything from an empty server to the new schema.
# Runs on the rehearsal copy and then, unchanged, on the real one.
prepare_database() {
  local rows
  say "Starting the new Postgres"
  compose up -d --no-build --wait postgres </dev/null
  [ "$(psql_db "$DB_NAME" -At -c "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'" </dev/null)" = 0 ] ||
    die "the new database is not empty."

  say "Restoring the dump"
  compose exec -T postgres pg_restore -U "$DB_USER" -d "$DB_NAME" --exit-on-error --single-transaction < "$1"
  rows="$(psql_db "$DB_NAME" -At -c "$ROW_COUNTS" </dev/null)"
  if ! diff "$1.rows" - <<< "$rows"; then
    # The rehearsal dump is taken while calls are running, so counts may move.
    [ "$2" = rehearsal ] || die "the restored rows differ from the old database (above)."
    echo "(rows written while the dump was running; harmless in a rehearsal)"
  fi

  say "Checking the schema against revision $LEGACY_REVISION"
  migrate_as_superuser python -m scripts.schema_check legacy

  say "Creating the database roles"
  bootstrap_roles
  set_role_passwords

  say "Stamping and migrating"
  migrate alembic stamp "$LEGACY_REVISION"
  migrate
  migrate alembic check
  migrate_as_superuser python -m scripts.schema_check head
}

use_built_release() {
  need built build
  VOXA_RELEASE="$(cat "$STATE/built")"
  [ "$VOXA_RELEASE" = "$(current_release)" ] || die "another commit is checked out now; run 'build' again."
  export VOXA_RELEASE
}

drop_rehearsal() { COMPOSE_PROJECT_NAME="$REHEARSAL" compose --profile '*' down --volumes </dev/null; }

rehearse() {
  use_built_release
  local started=$SECONDS
  rm -f "$STATE/rehearsed"
  # Its own project: separate containers, network and volume. Starts only
  # Postgres and the migrations, so it cannot place a call.
  trap drop_rehearsal EXIT
  drop_rehearsal
  export COMPOSE_PROJECT_NAME="$REHEARSAL"
  prepare_database "$STATE/snapshot.dump" rehearsal
  echo "$VOXA_RELEASE" > "$STATE/rehearsed"
  say "The rehearsal succeeded in $((SECONDS - started)) seconds. Expect about that plus two minutes of downtime."
}

failed_cutover() {
  echo "The cutover failed. Calls are down. To bring the old setup back: deploy/first_upgrade.sh rollback" >&2
}

cutover() {
  use_built_release
  [ "$(cat "$STATE/rehearsed" 2>/dev/null)" = "$VOXA_RELEASE" ] || die "run the 'rehearse' step for this release first."
  [ ! -e "$STATE/cutover.started" ] || die "a cutover was already started; run 'rollback' before trying again."
  local id volume="${PROJECT}_voxa-pgdata"
  old_pg psql -X -U "$DB_USER" -d "$DB_NAME" -c "SELECT status, count(*), max(created_at) AS newest
    FROM calls WHERE status IN ('dialing', 'ringing', 'in_progress') GROUP BY status" </dev/null
  confirm "cutover" "Calls listed above look active (a crashed call can stay listed).
This stops the old service. No call works until the 'start' step has finished."
  if docker volume inspect "$volume" >/dev/null 2>&1 </dev/null; then
    confirm "discard" "The volume $volume is left over from an earlier attempt. Its data is
deleted; 'rollback' saved a dump of it in $STATE. The old database is not touched."
    docker volume rm "$volume" </dev/null
  fi

  touch "$STATE/cutover.started"
  trap failed_cutover EXIT
  for id in $(container_of worker) $(container_of dashboard) $(container_of control-plane); do
    docker stop -t 960 "$id" </dev/null
  done
  say "Final dump: nothing writes to the old database any more"
  old_dump "$STATE/final.dump" || die "the dump failed or cannot be read back."
  mkdir -p "$BACKUP_DIR"
  cp -p "$STATE/final.dump" "$BACKUP_DIR/pre-first-upgrade-$(date -u +%Y%m%dT%H%M%SZ).dump"
  docker stop -t 60 "$(container_of postgres)" </dev/null
  # Containers only: their volumes and images stay for the rollback.
  containers -aq | xargs docker rm

  prepare_database "$STATE/final.dump" live
  set_release "$VOXA_RELEASE"
  printf '%s\t-\t-\t%s\n' "$VOXA_RELEASE" "$STATE/final.dump" >> "$RELEASE_LOG"
  touch "$STATE/cutover.done"
  trap - EXIT
  say "The database is upgraded. Next: deploy/first_upgrade.sh start"
}

failed_start() {
  echo "Not started. Fix it and run 'start' again, or go back: deploy/first_upgrade.sh rollback" >&2
}

start() {
  need cutover.done cutover
  use_built_release
  trap failed_start EXIT
  start_apps
  bash deploy/smoke.sh
  trap - EXIT
  say "Running. Continue with the admin claim and the checks in docs/DEPLOY.md."
}

rollback() {
  need snapshot.done snapshot
  local service image
  if [ ! -e "$STATE/cutover.started" ]; then
    echo "Nothing to roll back: the old setup was never stopped. $STATE can be deleted."
    return 0
  fi
  confirm "rollback" "Go back to the old setup? Calls, agents and sign-ins made since the cutover are
not in the old database. They are saved as a dump in $STATE first."
  if [ -n "$(container_of postgres)" ] && [ -e "$STATE/cutover.done" ]; then
    old_dump "$STATE/after-upgrade-$(date -u +%Y%m%dT%H%M%SZ).dump" ||
      confirm "lose" "The new database could not be dumped. Go back without saving it?"
  fi
  for service in caddy worker dashboard control-plane postgres; do
    service="$(container_of "$service")"
    [ -z "$service" ] || docker stop -t 60 "$service" </dev/null
  done
  containers -aq | xargs docker rm 2>/dev/null || true
  while IFS=$'\t' read -r service image; do
    docker tag "voxa-rollback:$service" "$image" </dev/null
  done < "$STATE/images"
  # Naming the services also starts those the old override put behind a profile.
  # shellcheck disable=SC2046
  old_compose up -d --no-build $(cat "$STATE/services") </dev/null
  # Not `up --wait`: the old worker image inherits a health check for the wrong
  # port and never becomes healthy.
  for _ in $(seq 1 60); do
    curl -fsS -m 2 -o /dev/null http://127.0.0.1:8000/health 2>/dev/null && break
    sleep 2
  done
  curl -fsS -m 5 http://127.0.0.1:8000/health || die "the old API does not answer; see: docker ps -a"
  rm -f "$STATE/cutover.started" "$STATE/cutover.done" "$STATE/rehearsed"
  say "The old setup is running from $STATE/old: do not delete that directory."
  echo "Its containers belong to compose project $PROJECT, as before."
}

case "${1:-}" in
  snapshot | build | rehearse | cutover | start | rollback) step="$1" && shift && "$step" "$@" ;;
  *) sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed -e '$d' -e 's/^# \{0,1\}//' && exit 1 ;;
esac
