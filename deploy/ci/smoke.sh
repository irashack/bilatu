#!/bin/sh
# The stack smoke test: run from deploy/ci on a Docker host.
set -eu
cd "$(dirname "$0")"
umask 077
printf 'smoke:%s\n' "$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')" > tokens
chmod 0644 tokens
token=$(cut -d: -f2 tokens)
down() { docker compose -f compose.smoke.yaml down -v --remove-orphans >/dev/null 2>&1 || true; rm -f tokens; }
trap down EXIT
docker compose -f compose.smoke.yaml up -d --build --quiet-pull
for _ in $(seq 60); do
  curl -sf http://127.0.0.1:18080/healthz >/dev/null && break
  sleep 2
done
curl -sf http://127.0.0.1:18080/healthz
echo
# The token goes on stdin (-K -), never in argv.
fetch() { printf 'header = "Authorization: Bearer %s"\n' "$token" | curl -s -K - --max-time 180 "$1"; }
for _ in $(seq 20); do                     # trawl's browser can take a while to start
  out=$(fetch 'http://127.0.0.1:18080/v1/fetch?url=https://example.com/&fresh=1')
  echo "$out" | grep -q '"ok":true' && break
  sleep 6
done
echo "$out" | head -c 600
echo
echo "$out" | grep -q '"ok":true' || { echo "smoke: the fetch did not come back ok"; docker compose -f compose.smoke.yaml logs --tail 40; exit 1; }
echo "$out" | grep -q '"via":"any-proxy/trawl' || { echo "smoke: not via the proxy lane"; exit 1; }
echo "$out" | grep -q '"via":"any-proxy/trawl/tier4' || { echo "smoke: trawl did not start at tier 4"; exit 1; }
docker compose -f compose.smoke.yaml logs proxy | grep -q 'example.com' \
  || { echo "smoke: the proxy never saw example.com"; docker compose -f compose.smoke.yaml logs proxy; exit 1; }
# The lane's per-request proxy wins over the browser-wide one.
sleep 60
echo "the browser's own traffic, through bgproxy:"
docker compose -f compose.smoke.yaml logs --no-log-prefix bgproxy | sort | uniq -c | sort -rn | head -20
if docker compose -f compose.smoke.yaml logs bgproxy | grep -q 'example.com'; then
  echo "smoke: the page went through the browser-wide proxy, not the lane's"; exit 1
fi
if docker compose -f compose.smoke.yaml logs bgproxy | grep -Eq 'aus5\.mozilla|update\.googleapis|gvt1\.com|openh264'; then
  echo "smoke: Firefox's update checks or media-plugin downloads are still on"; exit 1
fi
echo "smoke ok: Bilatu fetched example.com through the proxy lane"
