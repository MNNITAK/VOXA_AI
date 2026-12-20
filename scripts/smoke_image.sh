#!/usr/bin/env bash
# Build the image and boot it against a throwaway Postgres, the two ways it runs:
#
#   1. migrate service, then a production control plane (which only checks the
#      revision and never migrates);
#   2. a development control plane on an empty database (which migrates itself).
#
# Uses its own containers, network and random names; publishes no ports.
set -euo pipefail

cd "$(dirname "$0")/.."

id="voxa-smoke-$$"
image="${SMOKE_IMAGE:-$id}"
key="smoke-test-only"

cleanup() {
  docker rm -f "$id-pg" "$id-prod" "$id-dev" >/dev/null 2>&1 || true
  docker network rm "$id" >/dev/null 2>&1 || true
  [ -n "${SMOKE_IMAGE:-}" ] || docker rmi -f "$image" >/dev/null 2>&1 || true
}
trap cleanup EXIT

url() { echo "postgresql+asyncpg://voiceos:voiceos@$id-pg:5432/$1"; }

wait_healthy() {
  for _ in $(seq 1 45); do
    if docker exec "$1" curl -fsS http://localhost:8000/health >/dev/null 2>&1; then
      echo "ok: $1 is serving"
      return 0
    fi
    [ "$(docker inspect -f '{{.State.Running}}' "$1")" = true ] || break
    sleep 1
  done
  echo "FAIL: $1 did not become healthy" >&2
  docker logs --tail 50 "$1" >&2
  return 1
}

docker build -t "$image" .
docker network create "$id" >/dev/null
docker run -d --name "$id-pg" --network "$id" \
  -e POSTGRES_USER=voiceos -e POSTGRES_PASSWORD=voiceos -e POSTGRES_DB=voiceos \
  pgvector/pgvector:pg16 >/dev/null
# Over TCP: the entrypoint's temporary init server listens on the socket only.
for _ in $(seq 1 60); do
  docker exec "$id-pg" pg_isready -q -h 127.0.0.1 -U voiceos -d voiceos && break
  sleep 1
done
docker exec "$id-pg" createdb -U voiceos dev

docker run --rm --network "$id" -e DATABASE_URL="$(url voiceos)" "$image" alembic upgrade head
# Production refuses to start without its access settings; none of these are real.
docker run -d --name "$id-prod" --network "$id" -e ENVIRONMENT=production -e MASTER_KEY="$key" \
  -e AUTH_PROVIDER=clerk -e AUTH_ISSUER=https://clerk.example.com \
  -e AUTH_AUTHORIZED_PARTIES=https://app.example.com \
  -e SERVICE_TOKEN="$key-service-token-000000000000" -e PROXY_SECRET="$key-proxy-secret-0000000000000" \
  -e TELEPHONY_BACKEND=fake -e DATABASE_URL="$(url voiceos)" "$image" >/dev/null
wait_healthy "$id-prod"

docker run -d --name "$id-dev" --network "$id" -e ENVIRONMENT=development -e MASTER_KEY="$key" \
  -e TELEPHONY_BACKEND=fake -e DATABASE_URL="$(url dev)" "$image" >/dev/null
wait_healthy "$id-dev"
