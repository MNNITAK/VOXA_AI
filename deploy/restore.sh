#!/usr/bin/env bash
# Restore a dump made by backup.sh.
#
#   deploy/restore.sh test [FILE]      prove that a dump restores (default: the
#                                      newest); the live database is not touched
#   deploy/restore.sh replace FILE     make the dump the live database
#
# `replace` keeps the current database under another name and starts nothing.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

mode="${1:-}"
file="${2:-}"
[ "$mode" = test ] || [ "$mode" = replace ] || die "usage: deploy/restore.sh test [FILE] | replace FILE"
if [ -z "$file" ]; then
  [ "$mode" = test ] || die "name the dump to restore; see $BACKUP_DIR"
  file="$(ls -1t "$BACKUP_DIR"/*.dump 2>/dev/null | head -n 1)" || true
fi
[ -s "$file" ] || die "no such dump: ${file:-$BACKUP_DIR is empty}"

require_production_database
take_lock

# restore_into DATABASE: the dump, in a new database.
restore_into() {
  psql_db postgres -c "CREATE DATABASE \"$1\" TEMPLATE template0" </dev/null
  # Before: the dump's owners and grants name these roles. After: the restored
  # tables get their owner back even if the dump is older than the roles.
  bootstrap_roles "$1"
  pg_exec pg_restore -U "$DB_USER" -d "$1" --exit-on-error < "$file"
  bootstrap_roles "$1"
}

scratch="voxa_restore_$(date -u +%Y%m%d%H%M%S)"
stopped=""
finished() {
  local status=$?
  psql_db postgres -c "DROP DATABASE IF EXISTS \"$scratch\" WITH (FORCE)" </dev/null || true
  [ "$status" = 0 ] || [ -z "$stopped" ] ||
    echo "The restore failed and CALLS ARE DOWN. The live database was not replaced. To start it again: deploy/deploy.sh start" >&2
}
trap finished EXIT

# A dump is compressed; the tables and their indexes are many times larger.
need_space "$(docker_dir)" "$(($(wc -c < "$file") * 12 / 1048576 + 500))" "the restored database"
say "Restoring $file into $scratch"
restore_into "$scratch"
psql_db "$scratch" -At -F ' ' -c "$ROW_COUNTS" </dev/null
tables="$(psql_db "$scratch" -At -c "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'" </dev/null)"
[ "$tables" -gt 0 ] || die "the dump restored, but it contains no tables."

if [ "$mode" = test ]; then
  echo "ok: the dump restores ($tables tables, rows listed above)"
  exit 0
fi

old="${DB_NAME}_before_$(date -u +%Y%m%d%H%M%S)"
confirm "replace" "This stops calls and replaces the live database with
  $file
Everything written since that dump disappears from the service. The current
database is kept on this server as $old."

stopped=1
stop_apps
dump_database "$BACKUP_DIR/pre-restore-$(date -u +%Y%m%dT%H%M%SZ).dump"
set_role_passwords
psql_db postgres <<SQL
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('$DB_NAME', '$scratch');
BEGIN;
ALTER DATABASE "$DB_NAME" RENAME TO "$old";
ALTER DATABASE "$scratch" RENAME TO "$DB_NAME";
COMMIT;
SQL
stopped=""

revision="$(schema_revision)"
cat <<TXT

Restored. The schema is at revision ${revision:-none (made before Alembic)}. Nothing is
running; start the release that matches it:
  - the release that made this dump:  deploy/deploy.sh start
  - a newer one:                      deploy/deploy.sh
When all is well, free the space:
  docker compose exec postgres dropdb -U $DB_USER $old
TXT
