# Shared by the deploy scripts; sourced, not run. Operator guide: docs/DEPLOY.md
# shellcheck shell=bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

ENV_FILE="$ROOT/.env"
BACKUP_DIR="${BACKUP_DIR:-$HOME/voxa-backups}"
RELEASE_LOG="$BACKUP_DIR/releases.tsv"
# Fixed in docker-compose.yml. The user is the database superuser.
DB_USER=voiceos
DB_NAME=voiceos

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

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

# The value of a key in .env, without sourcing the file (it is not a script).
env_get() {
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" | tail -n 1 |
    sed -e 's/[[:space:]]*$//' -e "s/^'\(.*\)'\$/\1/" -e 's/^"\(.*\)"$/\1/'
}

# Records the release Compose should use. Touches no other line.
set_release() {
  local tmp
  tmp="$(mktemp)"
  grep -v '^VOXA_RELEASE=' "$ENV_FILE" > "$tmp" || true
  printf 'VOXA_RELEASE=%s\n' "$1" >> "$tmp"
  cat "$tmp" > "$ENV_FILE" # keeps the file's owner and mode
  rm -f "$tmp"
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

# SQL in the running database, as superuser: psql_db DATABASE [psql arguments]
psql_db() {
  local db="$1"
  shift
  compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$db" "$@"
}

schema_revision() {
  [ -n "$(psql_db "$DB_NAME" -At -c "SELECT to_regclass('public.alembic_version')" </dev/null)" ] || return 0
  psql_db "$DB_NAME" -At -c "SELECT version_num FROM alembic_version" </dev/null
}

# Table names and exact row counts, to compare two databases.
ROW_COUNTS="SELECT c.relname, (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM %I.%I', 'public', c.relname), false, true, '')))[1]
FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' ORDER BY 1"

# dump_database FILE: nothing appears under FILE unless the dump is complete.
dump_database() {
  local file="$1"
  umask 077
  mkdir -p "$(dirname "$file")"
  if ! compose exec -T postgres nice -n 19 pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc \
    </dev/null > "$file.partial"; then
    rm -f "$file.partial"
    die "pg_dump failed; no backup was made."
  fi
  # Reads every block back. `pg_restore --list` would accept a truncated file.
  if [ ! -s "$file.partial" ] ||
    ! compose exec -T postgres nice -n 19 pg_restore -f /dev/null < "$file.partial"; then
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

show_active_calls() {
  echo "Calls that look active (a crashed call can stay listed):"
  psql_db "$DB_NAME" -c "SELECT status, count(*), max(created_at) AS newest FROM calls
    WHERE status IN ('dialing', 'ringing', 'in_progress') GROUP BY status" </dev/null
}

# The order matters: the worker asks the control plane for every call's plan, so
# it starts after it and stops before it.
stop_apps() {
  say "Stopping the worker (waits up to 16 minutes for running calls to end)"
  compose stop worker </dev/null
  compose stop control-plane dashboard </dev/null
}

start_apps() {
  local service
  for service in control-plane worker dashboard caddy; do
    say "Starting $service"
    compose up -d --no-build --no-deps --wait --wait-timeout 180 "$service" </dev/null || {
      compose logs --tail 40 "$service" </dev/null >&2
      die "$service did not become healthy. Its last log lines are above."
    }
  done
  # A changed Caddyfile does not recreate the container.
  compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile </dev/null
}
