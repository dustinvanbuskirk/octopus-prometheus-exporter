#!/usr/bin/env bash
# End-to-end test: run the whole stack against dev/mock_octopus.py and check
# that every part works together.
#
#   dev/stack_test.sh          # from the repository root; needs Docker and curl
#   KEEP=1 dev/stack_test.sh   # leave the stack running afterwards
#
# It checks that the exporter is scraped, the alert rules and Alertmanager
# config load, all seven dashboards are provisioned, every panel query runs,
# Alertmanager receives a test alert and routes each team's alerts to the right
# receiver. The stack uses ports 1xxxx (see
# dev/docker-compose.mock.yml), so it can run next to a real stack.
set -euo pipefail

cd "$(dirname "$0")/.."
export OCTOPUS_URL=mock OCTOPUS_API_KEY=mock GRAFANA_ADMIN_PASSWORD=mock
# Throwaway sign-in for the mock stack's Grafana, set in dev/docker-compose.mock.yml.
grafana_auth="admin:${MOCK_GRAFANA_PASSWORD:-mock-stack-only}"
compose() { docker compose -f docker-compose.yml -f dev/docker-compose.mock.yml "$@"; }
failures=0
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1"; failures=$((failures + 1)); }

# Poll until a command succeeds or the timeout (seconds) runs out.
wait_for() {
  local timeout=$1; shift
  local end=$((SECONDS + timeout))
  until "$@" >/dev/null 2>&1; do
    if ((SECONDS >= end)); then return 1; fi
    sleep 3
  done
}

cleanup() {
  if [[ "${KEEP:-}" != 1 ]]; then compose down -v >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT

compose up -d --build --quiet-pull

metrics_ready() { curl -sf http://127.0.0.1:19810/metrics | grep -q '^octopus_inventory_up 1'; }
if wait_for 120 metrics_ready; then pass "exporter polls the mock"; else fail "exporter polls the mock"; fi

target_up() { curl -sf 'http://127.0.0.1:19090/api/v1/query?query=up' | grep -q '"1"\]'; }
if wait_for 120 target_up; then pass "Prometheus scrapes the exporter"; else fail "Prometheus scrapes the exporter"; fi

if compose exec -T prometheus promtool check rules /etc/prometheus/octopus-alerts.yml >/dev/null; then
  pass "alert rules are valid"; else fail "alert rules are valid"; fi
if compose exec -T alertmanager amtool check-config /etc/alertmanager/alertmanager.yml >/dev/null; then
  pass "Alertmanager config is valid"; else fail "Alertmanager config is valid"; fi

if [[ "$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:19090/-/reload)" != 200 ]]; then
  pass "Prometheus lifecycle API is off"; else fail "Prometheus lifecycle API is off"; fi

grafana_ready() { curl -sf -u "$grafana_auth" http://127.0.0.1:13000/api/health; }
wait_for 120 grafana_ready || true
dashboards=$(curl -s -u "$grafana_auth" 'http://127.0.0.1:13000/api/search?type=dash-db' |
  python3 -c 'import json, sys; print(len(json.load(sys.stdin)))' || echo 0)
if [[ "$dashboards" == 7 ]]; then pass "Grafana loads 7 dashboards"; else fail "Grafana loads 7 dashboards (found $dashboards)"; fi
if [[ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:13000/api/search)" == 401 ]]; then
  pass "Grafana refuses anonymous access"; else fail "Grafana refuses anonymous access"; fi

if python3 - <<'EOF'
import glob, json, re, sys, urllib.error, urllib.parse, urllib.request
subs = [("$__range_s", "86400"), ("$__rate_interval", "5m"), ("${__range}", "24h"), ("$__range", "24h"), ("$__interval", "1m")]
bad = 0
for path in sorted(glob.glob("grafana/dashboards/*.json")):
    for panel in json.load(open(path))["panels"]:
        for target in panel.get("targets", []):
            query = target.get("expr")
            if not query:
                continue
            for var, value in subs:
                query = query.replace(var, value)
            query = re.sub(r"\$\{?(instance|space)\}?", ".*", query)
            query = re.sub(r"\$\{?production\}?", "Production", query)
            try:
                urllib.request.urlopen("http://127.0.0.1:19090/api/v1/query?" + urllib.parse.urlencode({"query": query}))
            except urllib.error.HTTPError as err:
                bad += 1
                print(f"  {path} '{panel.get('title')}': {json.load(err).get('error')}")
sys.exit(1 if bad else 0)
EOF
then pass "every dashboard query runs"; else fail "every dashboard query runs"; fi

compose exec -T alertmanager amtool alert add alertname=StackTestAlert severity=warning team=platform \
  octopus_instance=local --alertmanager.url=http://localhost:9093 >/dev/null
alert_received() { curl -sf http://127.0.0.1:19093/api/v2/alerts | grep -q StackTestAlert; }
if wait_for 30 alert_received; then pass "Alertmanager receives a test alert"; else fail "Alertmanager receives a test alert"; fi

# Delivery depends on your SMTP server, so check where each kind of alert is routed instead.
route() { compose exec -T alertmanager amtool config routes test --config.file=/etc/alertmanager/alertmanager.yml "$@"; }
if [[ "$(route team=licensing severity=warning)" == licensing-team && "$(route team=platform severity=critical)" == platform-team ]]
then pass "alerts route to the licensing and platform teams"; else fail "alerts route to the licensing and platform teams"; fi

if ((failures)); then
  echo "$failures check(s) failed. Exporter log:"
  compose logs --no-color octopus-exporter | tail -40
  exit 1
fi
echo "All stack checks passed."
