#!/usr/bin/env bash
# Deploy the commit that is checked out.
#
#   deploy/deploy.sh         back up, build, migrate, restart, check
#   deploy/deploy.sh start   only start the release named in .env (after a
#                            restore, or when something stopped the service)
#
# The very first deploy onto the old server is deploy/first_upgrade.sh.
# Undo: deploy/rollback.sh
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

# How far the deploy got, for the message when it fails.
stage=preparing
running="$(env_get VOXA_RELEASE)"
release=""

finished() {
  local status=$?
  [ "$status" != 0 ] || return 0
  case "$stage" in
    stopped)
      echo "The deploy failed before the database changed, and CALLS ARE DOWN." >&2
      if [ -n "$running" ] && (export VOXA_RELEASE="$running" && start_apps) >&2; then
        echo "Release $running was started again. Nothing was deployed." >&2
      else
        echo "To restore service, fix the problem above and run: deploy/deploy.sh start" >&2
      fi
      ;;
    migrating)
      echo "The deploy failed and CALLS ARE DOWN. Go back with deploy/rollback.sh, or fix it and run deploy/deploy.sh again." >&2
      ;;
    started)
      echo "Release $release is running, but the check above failed. Fix it and run deploy/smoke.sh, or go back with deploy/rollback.sh." >&2
      ;;
  esac
}
trap finished EXIT

deploy() {
  local revision dump
  release="$(current_release)"
  require_tenancy
  require_production_database
  take_lock
  export VOXA_RELEASE="$release"
  python3 deploy/preflight.py </dev/null
  confirm "deploy" "Deploy $release (running: ${running:-nothing})? Calls are interrupted for a few minutes."

  start_postgres
  revision="$(schema_revision)"
  if [ -n "$(psql_db "$DB_NAME" -At -c "SELECT to_regclass('public.calls')" </dev/null)" ]; then
    [ -n "$revision" ] || die "this database predates Alembic; use deploy/first_upgrade.sh."
    require_no_active_calls
  fi

  say "Building $release"
  compose build control-plane dashboard </dev/null
  compose pull --quiet caddy </dev/null

  stage=stopped
  stop_apps
  say "Backing up"
  dump="$BACKUP_DIR/pre-deploy-$(date -u +%Y%m%dT%H%M%SZ).dump"
  dump_database "$dump"
  bootstrap_roles
  set_role_passwords

  say "Migrating"
  # Before anything changes, so that rollback.sh knows the way back.
  log_release "$release" "$revision" "$dump"
  stage=migrating
  migrate
  migrate alembic check
  set_release "$release"
  start_apps
  stage=started
  bash deploy/smoke.sh
  mark_good "$release"
  prune_releases "$release"
  stage=done
  say "Release $release is running. Undo with deploy/rollback.sh"
}

start() {
  [ -n "$running" ] || die "no release is recorded in .env; run deploy/deploy.sh."
  release="$running"
  require_production_database
  take_lock
  start_postgres
  start_apps
  stage=started
  bash deploy/smoke.sh
  mark_good "$release"
  stage=done
}

case "${1:-deploy}" in
  deploy | start) "${1:-deploy}" ;;
  *) die "usage: deploy/deploy.sh [start]" ;;
esac
