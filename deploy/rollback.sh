#!/usr/bin/env bash
# Go back to the last release that worked before the newest deploy.
#
# "Worked" means that it passed the smoke test, so deploying the same commit
# twice or trying several fixes does not lose the way back. Uses the images
# still on disk and takes about a minute. If the schema changed since, the old
# release cannot run on it: then the newest dump with its schema is restored
# too, after a separate question.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

require_production_database
[ -s "$RELEASE_LOG" ] || die "no deploy is recorded in $RELEASE_LOG"
release="$(tail -n 1 "$RELEASE_LOG" | cut -f 1)"
IFS=$'\t' read -r previous revision <<< "$(previous_good "$release")"
[ -n "$previous" ] || die "no earlier release has worked on this server.
After the first upgrade, deploy/first_upgrade.sh rollback returns to the old setup."
docker image inspect "voxa-ai-app:$previous" "voxa-ai-dashboard:$previous" >/dev/null </dev/null ||
  die "the images of $previous are gone. Run: git switch --detach $previous && deploy/deploy.sh"
# Services that run now and that release does not have: compose would leave them
# running, and a scheduler goes on calling people.
unknown=""
for service in $(containers --format '{{.Label "com.docker.compose.service"}}'); do
  git show "$previous:docker-compose.yml" "$previous:docker-compose.prod.yml" | grep "^  $service:" >/dev/null ||
    unknown="$unknown $service"
done
git diff --quiet "$previous" -- docker-compose.yml docker-compose.prod.yml deploy/caddy ||
  die "the compose files or the Caddyfile changed since. First run: git switch --detach $previous
(The next deploy starts with 'git switch main' again.)${unknown:+
That release does not know these services and leaves them running. Stop them now:
docker compose -f docker-compose.yml -f docker-compose.prod.yml stop$unknown}"
take_lock

skipped="$(tail -n 2 "$RELEASE_LOG" | head -n 1 | cut -f 1)"
if [ "$skipped" != "$previous" ] && [ "$skipped" != "$release" ]; then
  echo "Note: $skipped was deployed in between, but never passed the smoke test, so it is skipped."
fi

stage=preparing
finished() {
  [ "$?" != 0 ] || return 0
  shield
  if [ "$stage" = started ]; then
    tell "Release $previous is running again, but the check did not pass. Fix it and run deploy/smoke.sh."
  elif [ "$stage" = preparing ] && [ ! -e "$DOWN" ]; then
    tell "The rollback did not happen; nothing was stopped."
  else
    tell "The rollback stopped half way and CALLS ARE DOWN. Run deploy/rollback.sh again."
  fi
}
trap finished EXIT

confirm "rollback" "Go back from $release to $previous?"
start_postgres
export VOXA_RELEASE="$previous"
if [ "$(schema_revision)" != "$revision" ]; then
  dump="$(dump_of_revision "$revision")"
  [ -n "$dump" ] && [ -s "$dump" ] || die "the schema changed since, and the dump of revision $revision is missing."
  echo "The schema changed from $revision, so the database must go back as well."
  bash deploy/restore.sh replace "$dump"
else
  stop_apps
fi
for service in $unknown; do
  say "Stopping $service, which $previous does not have"
  docker stop "$(container_of "$service")" </dev/null
done
stage=starting
set_release "$previous"
start_apps
# What came after it is not a way back any more. Before the smoke test, which
# adds a release that passes at the end of this list.
awk -F '\t' -v to="$previous" '{line[NR] = $0} $1 "" == to {last = NR} END {for (i = 1; i <= last; i++) print line[i]}' \
  "$GOOD_LOG" > "$GOOD_LOG.new"
mv "$GOOD_LOG.new" "$GOOD_LOG"
log_release "$previous" "$revision"
stage=started
bash deploy/smoke.sh
say "Release $previous is running again."
