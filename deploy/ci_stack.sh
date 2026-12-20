#!/usr/bin/env bash
# CI only, against real containers on a throwaway machine: the first upgrade and
# its rollback, deploys with and without a schema change and their rollbacks,
# backup and restore. Replaces .env, so it refuses to run anywhere else.
#
# Starts every service the production stack has today. Not covered: the embedder
# (B1 writes its code), the old dashboard (it was never deployed), systemd
# timers, Let's Encrypt (localhost uses Caddy's own CA), a Clerk sign-in
# (made-up keys) and calls (TELEPHONY_BACKEND=fake).
set -euo pipefail
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "this only runs on a GitHub runner" >&2; exit 1; }
cd "$(dirname "${BASH_SOURCE[0]}")/.."

OLD=79ef884 # what the live server runs
PROJECT="$(basename "$PWD" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9_-')"
old_tree="$(mktemp -d)/old"
export SMOKE_CURL_OPTS=-k
export BACKUP_DIR="$HOME/voxa-backups"

step() { printf '\n######## %s\n' "$*"; }
secret() { python3 -c "import secrets; print(secrets.token_urlsafe(32))"; }
upgrade() { bash deploy/first_upgrade.sh "$@"; }
new_pg() { docker compose exec -T postgres psql -U voiceos -d voiceos -At -c "$1" </dev/null; }
expect() { [ "$2" = "$3" ] || { echo "FAIL: $1: expected '$2', got '$3'" >&2; return 1; }; echo "ok: $1"; }
# For .github/stack_report.py. The trap fires only here at the top level, so a
# check that fails says `false`, not `exit 1`.
trap 'echo "######## failed at line $LINENO"' ERR

# The tenancy scripts arrive with W0-T; the deploy scripts refuse to run without.
[ -f scripts/claim_default_workspace.py ] || touch scripts/claim_default_workspace.py

step "LiveKit, so that the worker can register and become healthy"
# Host network: publishes no Docker port, so the exposed-ports check stays strict.
docker run -d --name ci-livekit --network host livekit/livekit-server:v1.14.1 --dev --bind 0.0.0.0

step "The old deployment, as on the server"
master_key="$(secret)"
git worktree add --detach "$old_tree" "$OLD"
cat > .env <<ENV
MASTER_KEY=$master_key
ENVIRONMENT=development
API_KEY=$(secret)
DATABASE_URL=postgresql+asyncpg://voiceos:old-password@postgres:5432/voiceos
LIVEKIT_URL=ws://172.17.0.1:7880
LIVEKIT_API_KEY=devkey
LIVEKIT_API_SECRET=secret
TELEPHONY_BACKEND=fake
ENV
cat > docker-compose.override.yml <<'YAML'
services:
  postgres:
    # Another C library than the new image, the case the volume split is for.
    image: postgres:16-bookworm
    profiles: !reset []
    ports: !reset []
    environment: {POSTGRES_PASSWORD: old-password}
  control-plane:
    depends_on: {postgres: {condition: service_healthy}}
    ports: !override ["127.0.0.1:8000:8000"]
  worker: {profiles: [worker]}
  dashboard: {profiles: [dashboard]}
YAML
cp .env docker-compose.override.yml "$old_tree/"
(cd "$old_tree" && docker compose -p "$PROJECT" up -d --build --wait postgres control-plane)
# Without --wait: its inherited health check probes the wrong port.
(cd "$old_tree" && docker compose -p "$PROJECT" up -d --build worker)
docker exec -i "$(docker ps -q --filter label=com.docker.compose.service=postgres)" \
  psql -v ON_ERROR_STOP=1 -U voiceos -d voiceos <<'SQL'
-- The live database has no alembic_version.
DROP TABLE IF EXISTS alembic_version;
INSERT INTO agents (id, name, description, config, is_active, version, created_at, updated_at, workspace_id)
  VALUES ('a1', 'Asha', '', '{}', true, 1, now(), now(), 'default');
INSERT INTO phone_numbers (id, e164, label, inbound_enabled, outbound_caller_id, provider, monthly_cost_usd,
  is_active, created_at, updated_at, workspace_id)
  VALUES ('n1', '+918000000001', '', true, true, '', 0, true, now(), now(), 'default');
SQL

step "snapshot"
upgrade snapshot "$OLD"
rm docker-compose.override.yml
umask 077
rm .env
cat > .env <<ENV
MASTER_KEY=$master_key
COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml
DOMAIN=localhost
ACME_EMAIL=ci@example.com
POSTGRES_PASSWORD=$(secret)
DATABASE_URL=postgresql+asyncpg://voxa_app:$(secret)@postgres:5432/voiceos
MIGRATE_DATABASE_URL=postgresql+asyncpg://voxa_owner:$(secret)@postgres:5432/voiceos
SERVICE_TOKEN=$(secret)
PROXY_SECRET=$(secret)
AUTH_ISSUER=https://clerk.example.com
NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY=pk_test_$(printf 'clerk.example.com$' | base64)
CLERK_SECRET_KEY=sk_test_$(secret)
LIVEKIT_URL=ws://172.17.0.1:7880
LIVEKIT_API_KEY=devkey
LIVEKIT_API_SECRET=secret
SHARED_DID=+918000000001
TELEPHONY_BACKEND=fake
ENV
umask 022

step "metadata block"
# The runner is a cloud VM itself, so this is the real thing, not a stand-in.
probe() { docker run --rm --entrypoint curl voxa-rollback:control-plane -s -m 5 -o /dev/null -w '%{http_code}' http://169.254.169.254/ || true; }
[ "$(probe)" != 000 ] || { echo "the metadata server is not reachable here, so the check below would prove nothing" >&2; false; }
bash deploy/block_metadata.sh
bash deploy/block_metadata.sh # twice, to show that the rules are not duplicated
expect "two rules" 2 "$(sudo iptables -S DOCKER-USER | grep -c 169.254.169.254)"
expect "containers cannot reach the metadata server" 000 "$(probe)"
sudo systemctl restart docker
expect "still blocked after Docker restarts" 000 "$(probe)"
docker start ci-livekit
(cd "$old_tree" && docker compose -p "$PROJECT" up -d --no-build --wait postgres control-plane &&
  docker compose -p "$PROJECT" up -d --no-build worker)

step "build, rehearse, cutover, start"
if echo deploy | bash deploy/deploy.sh; then
  echo "FAIL: deploy.sh ran on the old setup" >&2
  false
fi
upgrade build
upgrade rehearse
expect "the rehearsal left the old API running" 200 \
  "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/health)"
echo cutover | upgrade cutover
upgrade start
expect "the agent survived" Asha "$(new_pg "SELECT name FROM agents WHERE id = 'a1'")"
expect "the shared number moved" platform "$(new_pg "SELECT workspace_id FROM phone_numbers")"
expect "the worker has the highest CPU weight" 2048 \
  "$(docker inspect -f '{{.HostConfig.CpuShares}}' "$(docker compose ps -q worker)")"
expect "the API runs as the limited role" voxa_app \
  "$(new_pg "SELECT DISTINCT usename FROM pg_stat_activity WHERE usename LIKE 'voxa_%'")"

step "rollback to the old deployment, then forward again"
docker compose stop postgres # the rollback has to start it to save its data
echo rollback | upgrade rollback
test -s "$(cat "$HOME/voxa-first-upgrade/rollback.dump")"
expect "the old worker is back" running \
  "$(docker inspect -f '{{.State.Status}}' "$(docker ps -q --filter label=com.docker.compose.service=worker)")"
expect "the old API answers" 200 "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/health)"
upgrade rehearse
printf 'cutover\ndiscard\n' | upgrade cutover
upgrade start

step "backup and test restore"
bash deploy/backup.sh daily
bash deploy/restore.sh test

step "routine deploy and its rollback"
first="$(git rev-parse --short=12 HEAD)"
git -c user.name=ci -c user.email=ci@example.com commit -q --allow-empty -m "next release"
echo deploy | bash deploy/deploy.sh
expect "the new release runs" "voxa-ai-app:$(git rev-parse --short=12 HEAD)" \
  "$(docker inspect -f '{{.Config.Image}}' "$(docker compose ps -q control-plane)")"
echo rollback | bash deploy/rollback.sh
expect "the previous release runs" "voxa-ai-app:$first" \
  "$(docker inspect -f '{{.Config.Image}}' "$(docker compose ps -q control-plane)")"

step "interrupted deploys bring the running release back"
# The traps run in this machine's bash 5; the unit tests also run in bash 3.2.
api() { curl -sk -o /dev/null -w '%{http_code}' https://localhost/health; }
for signal in INT HUP TERM; do
  log="$(mktemp)"
  set -m # its own process group, as in a terminal
  (echo deploy | bash deploy/deploy.sh) > "$log" 2>&1 &
  deploy=$!
  set +m
  for _ in $(seq 1 300); do
    ! grep -q "Stopping the worker" "$log" || break
    sleep 1
  done
  kill -s "$signal" -- "-$deploy"
  code=0
  wait "$deploy" || code=$?
  cat "$log"
  [ "$code" != 0 ] || { echo "FAIL: $signal did not stop the deploy" >&2; false; }
  # A hangup kills the subshell around the script too, before the restart ends.
  for _ in $(seq 1 180); do
    ! tail -n 1 "$BACKUP_DIR/last-failure.log" | grep -q "was started again" || break
    sleep 1
  done
  echo "last-failure.log:"
  cat "$BACKUP_DIR/last-failure.log"
  expect "$signal: the script says so" 1 "$(tail -n 1 "$BACKUP_DIR/last-failure.log" | grep -c "was started again")"
  expect "$signal: the API answers" 200 "$(api)"
  expect "$signal: the previous release runs" "voxa-ai-app:$first" \
    "$(docker inspect -f '{{.Config.Image}}' "$(docker compose ps -q worker)")"
  : > "$BACKUP_DIR/last-failure.log"
done

step "a deploy that changes the schema, and its rollback"
head="$(new_pg "SELECT version_num FROM alembic_version")"
cat > migrations/versions/ci_probe.py <<PY
"""CI only: a new revision, so that the previous release cannot run on this schema."""

revision = "ci_probe"
down_revision = "$head"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
PY
git add migrations
git -c user.name=ci -c user.email=ci@example.com commit -q -m "schema change"
echo deploy | bash deploy/deploy.sh
expect "the new schema is live" ci_probe "$(new_pg "SELECT version_num FROM alembic_version")"
new_pg "UPDATE agents SET name = 'written later' WHERE id = 'a1'"
printf 'rollback\nreplace\n' | bash deploy/rollback.sh
expect "the schema is back" "$head" "$(new_pg "SELECT version_num FROM alembic_version")"
expect "so is the data from before" Asha "$(new_pg "SELECT name FROM agents WHERE id = 'a1'")"
expect "the previous release runs" "voxa-ai-app:$first" \
  "$(docker inspect -f '{{.Config.Image}}' "$(docker compose ps -q control-plane)")"

step "replace the database with a backup"
new_pg "UPDATE agents SET name = 'changed' WHERE id = 'a1'"
echo replace | bash deploy/restore.sh replace "$(ls -1t "$BACKUP_DIR"/daily-*.dump | head -n 1)"
bash deploy/deploy.sh start
expect "the backup's data is back" Asha "$(new_pg "SELECT name FROM agents WHERE id = 'a1'")"

step "all passed"
