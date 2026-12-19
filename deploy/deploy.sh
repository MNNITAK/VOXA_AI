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
  shield
  case "$stage" in
    preparing)
      tell "Stopped before anything changed."
      ;;
    stopped)
      tell "The deploy stopped before the database changed, and CALLS ARE DOWN."
      [ -z "$running" ] || [ -n "${STUCK:-}" ] || tell "Starting release $running again; wait for the result."
      if [ -n "$running" ] && [ -z "${STUCK:-}" ] && restart_apps "$running"; then
        tell "Release $running was started again. Nothing was deployed."
      else
        tell "CALLS ARE DOWN. Details: $REPORT"
        tell "To restore service, fix the problem and run: deploy/deploy.sh start"
      fi
      ;;
    migrating)
      tell "The deploy stopped half way and CALLS ARE DOWN. Go back with deploy/rollback.sh, or fix it and run deploy/deploy.sh again."
      ;;
    starting)
      tell "Not every service is running, so CALLS MAY BE DOWN. Run deploy/deploy.sh start again."
      ;;
    started)
      tell "Release $release is running, but the check did not pass. Fix it and run deploy/smoke.sh until it passes: only then can a rollback return to this release. Or go back with deploy/rollback.sh."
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

  # Before anything changes, so that rollback.sh knows the way back.
  log_release "$release" "$revision" "$dump"
  stage=migrating
  say "Migrating"
  migrate
  migrate alembic check
  set_release "$release"
  start_apps
  stage=started
  bash deploy/smoke.sh
  stage=done
  prune_releases "$release" "$running"
  say "Release $release is running. Undo with deploy/rollback.sh"
}

start() {
  [ -n "$running" ] || die "no release is recorded in .env; run deploy/deploy.sh."
  release="$running"
  require_production_database
  take_lock
  stage=starting
  start_postgres
  start_apps
  stage=started
  bash deploy/smoke.sh
  stage=done
}

case "${1:-deploy}" in
  deploy | start) "${1:-deploy}" ;;
  *) die "usage: deploy/deploy.sh [start]" ;;
esac
