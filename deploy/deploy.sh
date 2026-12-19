#!/usr/bin/env bash
# Deploy the commit that is checked out.
#
#   deploy/deploy.sh         back up, build, migrate, restart, check
#   deploy/deploy.sh start   only start the release named in .env (after a
#                            restore or a reboot problem)
#
# The very first deploy onto the old server is deploy/first_upgrade.sh.
# Undo: deploy/rollback.sh
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

deploy() {
  local release previous revision dump
  release="$(current_release)"
  previous="$(env_get VOXA_RELEASE)"
  require_tenancy
  export VOXA_RELEASE="$release"
  python3 deploy/preflight.py </dev/null

  compose up -d --no-build --wait postgres </dev/null
  revision="$(schema_revision)"
  if [ -z "$revision" ] && [ -n "$(psql_db "$DB_NAME" -At -c "SELECT to_regclass('public.calls')" </dev/null)" ]; then
    die "this database predates Alembic; use deploy/first_upgrade.sh."
  fi
  [ -z "$revision" ] || show_active_calls
  confirm "deploy" "Deploy $release (running: ${previous:-nothing})? Calls are interrupted for a few
minutes. Building also takes CPU from running calls, so do this when there are none."

  say "Building $release"
  compose build control-plane dashboard </dev/null
  compose pull --quiet caddy </dev/null

  stop_apps
  say "Backing up"
  dump="$BACKUP_DIR/pre-deploy-$(date -u +%Y%m%dT%H%M%SZ).dump"
  dump_database "$dump"
  # Before anything changes, so that rollback.sh knows the way back.
  printf '%s\t%s\t%s\t%s\n' "$release" "${previous:--}" "${revision:--}" "$dump" >> "$RELEASE_LOG"
  trap 'echo "Deploy failed. To go back: deploy/rollback.sh" >&2' EXIT

  say "Migrating"
  bootstrap_roles
  set_role_passwords
  migrate
  migrate alembic check
  set_release "$release"
  start_apps
  bash deploy/smoke.sh
  trap - EXIT
  say "Release $release is running. Undo with deploy/rollback.sh"
}

case "${1:-deploy}" in
  deploy) deploy ;;
  start)
    compose up -d --no-build --wait postgres </dev/null
    start_apps
    bash deploy/smoke.sh
    ;;
  *) die "usage: deploy/deploy.sh [start]" ;;
esac
