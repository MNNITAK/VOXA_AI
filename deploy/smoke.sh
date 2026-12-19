#!/usr/bin/env bash
# Check the running deployment from outside: deploy/smoke.sh
# Places no call and changes nothing. SMOKE_CURL_OPTS=-k accepts the certificate
# Caddy issues itself for localhost.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

domain="$(env_get DOMAIN)"
base="https://$domain"
failed=0

check() { # description, expected (regular expression), actual
  if [[ "$3" =~ ^($2)$ ]]; then echo "ok:   $1"; else
    echo "FAIL: $1 (expected $2, got ${3:-nothing})" >&2
    failed=1
  fi
}
# shellcheck disable=SC2086 # options are split on purpose
status() { curl -sS --path-as-is -m 15 ${SMOKE_CURL_OPTS:-} -o /dev/null -w '%{http_code}' "$@" || true; }

# The first start has to fetch a certificate from Let's Encrypt.
for _ in $(seq 1 24); do
  [ "$(status "$base/health" 2>/dev/null)" != 200 ] || break
  [ "${waiting:-}" ] || echo "Waiting up to 2 minutes for $base (the first certificate takes a while)"
  waiting=1
  sleep 5
done

check "health" 200 "$(status "$base/health")"
check "landing page" 200 "$(status "$base/start")"
check "the API refuses anonymous requests" 401 "$(status "$base/api/v1/agents")"
check "a forged internal token does not help" 404 "$(status -H 'X-Service-Token: x' "$base/internal/v1/credentials")"
for path in /internal //internal/v1/credentials /%69nternal/v1/credentials \
  /api/v1/../../internal/v1/credentials /api/v1/%2e%2e/%2e%2e/internal/v1/credentials; do
  check "not reachable: $path" 404 "$(status "$base$path")"
done
check "http redirects to https" "301|308" "$(status "http://$domain/")"
# shellcheck disable=SC2086
headers="$(curl -sS -m 15 ${SMOKE_CURL_OPTS:-} -o /dev/null -D - "$base/health" | tr -d '\r' | tr 'A-Z' 'a-z')" || true
for header in strict-transport-security x-content-type-options x-frame-options; do
  check "header $header" 1 "$(grep -c "^$header:" <<< "$headers" || true)"
done

# What runs, and whether it is one release in good health.
release="$(env_get VOXA_RELEASE)"
for service in control-plane worker scheduler dashboard; do
  image=voxa-ai-app
  [ "$service" != dashboard ] || image=voxa-ai-dashboard
  check "$service runs release ${release:-?} and is healthy" "$image:$release healthy" \
    "$(docker inspect -f '{{.Config.Image}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$(container_of "$service")" </dev/null || true)"
done

# What Docker really published, whatever the compose files say.
published="$(docker ps --format '{{.Names}} {{.Ports}}' | grep -E '(0\.0\.0\.0|\[::\]):[0-9]' || true)"
check "only caddy publishes ports" "" "$(awk 'NF && $1 !~ /caddy/ {print $1}' <<< "$published")"
check "caddy publishes 80 and 443 only" "443 80 " \
  "$(grep -oE '(0\.0\.0\.0|\[::\]):[0-9]+(-[0-9]+)?' <<< "$published" | sed 's/.*://' | sort -u | tr '\n' ' ')"

# From inside a container: no cloud credentials, but working DNS (on GCP both
# are the same address). The rule is for the whole host, so one container will do.
check "containers cannot reach the metadata server (deploy/block_metadata.sh)" 000 \
  "$(compose exec -T control-plane curl -s -m 5 -o /dev/null -w '%{http_code}' http://169.254.169.254/ </dev/null || true)"
check "containers can resolve names" ok \
  "$(compose exec -T control-plane getent hosts github.com </dev/null >/dev/null && echo ok || true)"

[ "$failed" = 0 ] || die "smoke test failed."
# Here and not only in deploy.sh: this is also how an operator repeats the check
# after a fix, and rollback.sh returns only to releases that passed.
mark_good "$release"
echo "smoke test passed"
