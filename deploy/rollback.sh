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
git diff --quiet "$previous" -- docker-compose.yml docker-compose.prod.yml deploy/caddy ||
  die "the compose files or the Caddyfile changed since. First run: git switch --detach $previous
(The next deploy starts with 'git switch main' again.)"
take_lock

stopped=""
finished() {
  [ "$?" = 0 ] || [ -z "$stopped" ] ||
    echo "The rollback did not finish and calls may be down. Fix the problem above and run deploy/rollback.sh again." >&2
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
  stopped=1
else
  stopped=1
  stop_apps
fi
set_release "$previous"
start_apps
bash deploy/smoke.sh
log_release "$previous" "$revision"
# What came after it is not a way back any more.
awk -F '\t' -v to="$previous" '{line[NR] = $0} $1 == to {last = NR} END {for (i = 1; i <= last; i++) print line[i]}' \
  "$GOOD_LOG" > "$GOOD_LOG.new"
mv "$GOOD_LOG.new" "$GOOD_LOG"
say "Release $previous is running again."
