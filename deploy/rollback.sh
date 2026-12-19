#!/usr/bin/env bash
# Go back to the release before the last deploy: deploy/rollback.sh
#
# Uses the images still on disk, so it takes about a minute. If the last deploy
# changed the schema, the old release cannot run on it: then the dump taken
# right before that deploy is restored too, after a separate question.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

[ -s "$RELEASE_LOG" ] || die "no deploy is recorded in $RELEASE_LOG"
IFS=$'\t' read -r release previous revision dump < <(tail -n 1 "$RELEASE_LOG")
[ "$previous" != - ] && [ "$previous" != "$release" ] || die \
  "there is no earlier release to go back to. After the first deploy, use deploy/first_upgrade.sh rollback."
docker image inspect "voxa-ai-app:$previous" "voxa-ai-dashboard:$previous" >/dev/null </dev/null ||
  die "the images of $previous are gone. Check out that commit and run deploy/deploy.sh."
if ! git diff --quiet "$previous" -- docker-compose.yml docker-compose.prod.yml deploy/caddy; then
  die "the compose files or the Caddyfile changed since. First run: git checkout $previous"
fi

confirm "rollback" "Go back from $release to $previous?"
compose up -d --no-build --wait postgres </dev/null
export VOXA_RELEASE="$previous"
if [ "$(schema_revision)" != "$revision" ]; then
  echo "The schema changed from $revision, so the database must go back as well."
  bash deploy/restore.sh replace "$dump"
else
  stop_apps
fi
set_release "$previous"
printf '%s\t-\t%s\t%s\n' "$previous" "$revision" "$dump" >> "$RELEASE_LOG"
start_apps
bash deploy/smoke.sh
say "Release $previous is running again."
