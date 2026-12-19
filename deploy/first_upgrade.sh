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

LEGACY_REVISION=d8b1c05e7742
REHEARSAL="$PROJECT-rehearsal"

need() { [ -e "$STATE/$1" ] || die "run the '$2' step first."; }

# FILE: a complete dump of whichever Postgres is running, with its row counts.
dump_with_counts() {
  (dump_database "$1") && psql_db "$DB_NAME" -At -c "$ROW_COUNTS" </dev/null > "$1.rows"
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
  [ -n "$(container_of postgres)" ] || die \
    "no running postgres container in compose project '$PROJECT'. Check 'docker compose ls' and set COMPOSE_PROJECT_NAME."
  if [ "$(pg_volume_of "$(container_of postgres)")" = "$NEW_VOLUME" ] || [ -s "$GOOD_LOG" ]; then
    die "this server already runs the new setup; there is no old one to save. Use deploy/deploy.sh."
  fi
  if [ -e "$STATE/snapshot.done" ]; then
    die "there is a snapshot in $STATE already; go on with 'build'. (The final dump is made during the cutover, so it need not be fresh.)"
  elif [ -e "$STATE" ]; then
    mv "$STATE" "$STATE.failed-$(date -u +%Y%m%dT%H%M%SZ)"
    echo "An unfinished snapshot was moved aside."
  fi
  umask 077
  mkdir -p "$STATE"

  say "Comparing the old Postgres with the new image (for information: the volume is not shared)"
  pg_exec postgres --version </dev/null
  pg_exec sh -c '. /etc/os-release; echo "$PRETTY_NAME, postgres uid $(id -u postgres)"' </dev/null
  psql_db "$DB_NAME" -c "SELECT datcollate, datcollversion AS created_with,
    pg_database_collation_actual_version(oid) AS running_with FROM pg_database WHERE datname = current_database()" </dev/null

  say "Saving the old files, settings and images"
  # A failed or deleted snapshot leaves its entry behind, and git then refuses.
  git worktree prune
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
  dump_with_counts "$STATE/snapshot.dump" || die "the snapshot is not complete. Run this step again."
  touch "$STATE/snapshot.done"
  cat "$STATE/snapshot.dump.rows"
  say "Saved in $STATE. Running services: $(tr '\n' ' ' < "$STATE/services")"
  echo "Copy $STATE/snapshot.dump off this server. Put the whole .env in a
password manager, now and again after you have edited it: without it the dump is of no use."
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
  require_no_active_calls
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
  start_postgres
  [ "$(psql_db "$DB_NAME" -At -c "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'" </dev/null)" = 0 ] ||
    die "the new database is not empty."

  say "Restoring the dump"
  need_space "$(docker_dir)" "$(($(wc -c < "$1") * 12 / 1048576 + 500))" "the restored database"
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

# Steps that leave the old service alone.
untouched() {
  [ "$?" != 0 ] || return 0
  shield
  tell "The '$step' step did not finish. The running service was not touched."
}
drop_rehearsal() { COMPOSE_PROJECT_NAME="$REHEARSAL" compose --profile '*' down --volumes </dev/null; }

finish_rehearsal() {
  local status=$?
  shield
  drop_rehearsal
  [ "$status" = 0 ] || tell "The rehearsal did not finish. The old service was not touched."
  exit "$status"
}

rehearse() {
  use_built_release
  local started=$SECONDS
  rm -f "$STATE/rehearsed"
  # Its own project: separate containers, network and volume. Starts only
  # Postgres and the migrations, so it cannot place a call.
  trap finish_rehearsal EXIT
  drop_rehearsal
  export COMPOSE_PROJECT_NAME="$REHEARSAL"
  prepare_database "$STATE/snapshot.dump" rehearsal
  echo "$VOXA_RELEASE" > "$STATE/rehearsed"
  say "The rehearsal succeeded in $((SECONDS - started)) seconds. Expect about that plus two minutes of downtime."
}

failed_cutover() {
  [ "$?" != 0 ] || return 0
  shield
  tell "The cutover did not finish and CALLS ARE DOWN. To bring the old setup back: deploy/first_upgrade.sh rollback"
}

cutover() {
  use_built_release
  [ "$(cat "$STATE/rehearsed" 2>/dev/null)" = "$VOXA_RELEASE" ] || die "run the 'rehearse' step for this release first."
  [ ! -e "$STATE/cutover.started" ] || die "a cutover was already started; run 'rollback' before trying again."
  trap untouched EXIT
  local id dump
  psql_db "$DB_NAME" -c "SELECT status, count(*), max(created_at) AS newest
    FROM calls WHERE status IN ('dialing', 'ringing', 'in_progress') GROUP BY status" </dev/null
  confirm "cutover" "Calls listed above look active (a crashed call can stay listed).
This stops the old service. No call works until the 'start' step has finished.
Sign-up must already be restricted in Clerk (docs/DEPLOY.md, step 0)."
  take_lock
  if volume_exists "$NEW_VOLUME"; then
    # Written to by real users only if an earlier cutover got that far.
    if [ -e "$STATE/new-volume.used" ]; then
      dump="$(cat "$STATE/rollback.dump" 2>/dev/null)" || true
      [ -n "$dump" ] && dump_is_readable "$dump" || die \
        "$NEW_VOLUME holds data written after an earlier cutover, and there is no readable dump of it.
If you are sure that nothing in it is needed: docker volume rm $NEW_VOLUME && rm $STATE/new-volume.used"
      echo "Data written after the earlier cutover is saved in $dump."
    fi
    confirm "discard" "The volume $NEW_VOLUME is left over from an earlier attempt and is deleted now.
The old database is not touched."
    docker volume rm "$NEW_VOLUME" </dev/null
    rm -f "$STATE/new-volume.used"
  fi

  rm -f "$STATE/rollback.dump"
  trap failed_cutover EXIT
  touch "$STATE/cutover.started"
  for id in $(container_of worker) $(container_of dashboard) $(container_of control-plane); do
    docker stop -t 960 "$id" </dev/null
  done
  say "Final dump: nothing writes to the old database any more"
  dump_with_counts "$STATE/final.dump"
  mkdir -p "$BACKUP_DIR"
  cp -p "$STATE/final.dump" "$BACKUP_DIR/pre-first-upgrade-$(date -u +%Y%m%dT%H%M%SZ).dump"
  docker stop -t 60 "$(container_of postgres)" </dev/null
  # Containers only: their volumes and images stay for the rollback.
  containers -aq | xargs docker rm

  prepare_database "$STATE/final.dump" live
  set_release "$VOXA_RELEASE"
  log_release "$VOXA_RELEASE"
  touch "$STATE/new-volume.used" "$STATE/cutover.done"
  trap - EXIT
  say "The database is upgraded. Next: deploy/first_upgrade.sh start"
}

services_up=""
failed_start() {
  [ "$?" != 0 ] || return 0
  shield
  if [ -n "$services_up" ]; then
    tell "All services are running, but the check did not pass. Fix it and run deploy/smoke.sh until it passes, or go back: deploy/first_upgrade.sh rollback"
  else
    tell "The 'start' step did not finish, so CALLS MAY BE DOWN. Run 'start' again, or go back: deploy/first_upgrade.sh rollback"
  fi
}

start() {
  if [ -n "$services_up" ]; then
    echo "All services are running, but the check above failed. Fix it and run deploy/smoke.sh, or go back: deploy/first_upgrade.sh rollback" >&2
  else
    echo "Not every service started. Fix it and run 'start' again, or go back: deploy/first_upgrade.sh rollback" >&2
  fi
}

start() {
  need cutover.done cutover
  trap failed_start EXIT
  use_built_release
  require_production_database
  take_lock
  # From now on the new database changes again: an earlier dump is out of date.
  rm -f "$STATE/rollback.dump"
  start_postgres
  start_apps
  services_up=1
  bash deploy/smoke.sh
  trap - EXIT
  say "Running. Continue with step 6 in docs/DEPLOY.md: the admin claim and the checks."
}

# What users wrote since the cutover exists only in the new database. The apps
# are stopped by now, so nothing is written after this dump.
save_new_data() {
  local file id
  # Before cutover.done it is a mere copy.
  [ -e "$STATE/cutover.done" ] || return 0
  id="$(container_of postgres)"
  # The old one runs: an earlier rollback got past this point and then stopped.
  [ -z "$id" ] || [ "$(pg_volume_of "$id")" = "$NEW_VOLUME" ] || return 0
  # Always a new dump. One from an interrupted rollback may miss what was
  # written since, if the service ran again.
  rm -f "$STATE/rollback.dump"
  if [ -z "$id" ]; then
    echo "The new Postgres is not running; starting it to save its data."
    VOXA_RELEASE="$(cat "$STATE/built")" start_postgres || true
  fi
  file="$STATE/after-upgrade-$(date -u +%Y%m%dT%H%M%SZ).dump"
  if dump_with_counts "$file"; then
    echo "$file" > "$STATE/rollback.dump"
    echo "Saved what was written since the cutover: $file"
  else
    confirm "lose" "The new database could NOT be saved. Go back anyway? What was written since the
cutover then stays only in the volume $NEW_VOLUME."
  fi
}

stopping=""
failed_rollback() {
  [ "$?" != 0 ] || return 0
  shield
  if [ -n "$stopping" ]; then
    tell "The rollback did not finish and CALLS ARE DOWN. Run it again: deploy/first_upgrade.sh rollback
Or stay on the new setup: deploy/first_upgrade.sh start"
  else
    tell "The rollback did not start; nothing was stopped."
  fi
}

rollback() {
  need snapshot.done snapshot
  local service id image
  if [ ! -e "$STATE/cutover.started" ]; then
    echo "Nothing to roll back: the old setup is still the live one, and no data was changed."
    echo "Keep $STATE. It is what lets the deploy scripts see that the upgrade is not finished."
    return 0
  fi
  trap failed_rollback EXIT
  confirm "rollback" "Go back to the old setup? Calls, agents and sign-ins made since the cutover are
not in the old database. They are saved as a dump in $STATE first."
  take_lock
  stopping=1
  for service in caddy scheduler worker dashboard control-plane; do
    id="$(container_of "$service")"
    [ -z "$id" ] || docker stop -t 60 "$id" </dev/null
  done
  save_new_data
  id="$(container_of postgres)"
  [ -z "$id" ] || docker stop -t 60 "$id" </dev/null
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
  # Releases and dumps of the abandoned attempt are no way back for the next one.
  for image in "$RELEASE_LOG" "$GOOD_LOG"; do
    [ ! -f "$image" ] || mv "$image" "$image.$(date -u +%Y%m%dT%H%M%SZ)"
  done
  rm -f "$STATE/cutover.started" "$STATE/cutover.done" "$STATE/rehearsed"
  say "The old setup is running from $STATE/old: do not delete or move $STATE."
  echo "To try the upgrade again: build, rehearse, cutover."
}

case "${1:-}" in
  snapshot | build | rehearse | cutover | start | rollback)
    step="$1"
    shift
    case "$step" in snapshot | build | rehearse) trap untouched EXIT ;; esac
    "$step" "$@"
    ;;
  *) sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed -e '$d' -e 's/^# \{0,1\}//' && exit 1 ;;
esac
