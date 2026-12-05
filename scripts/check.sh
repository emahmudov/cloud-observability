#!/usr/bin/env bash
# Readiness and data checks for the local stack. Uses only unauthenticated
# local endpoints and prints no secrets. Exit code 1 if a readiness check fails.
set -uo pipefail

MIMIR=${MIMIR_URL:-http://127.0.0.1:9009}
LOKI=${LOKI_URL:-http://127.0.0.1:3100}
GRAFANA=${GRAFANA_URL:-http://127.0.0.1:3000}
ALLOY=${ALLOY_URL:-http://127.0.0.1:12345}
fail=0

ready() {
  local name=$1 url=$2 code i
  # Loki and Mimir start their "min ready duration" clock on the first probe,
  # so retry for up to 30 s before reporting a failure.
  for i in $(seq 1 10); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$url")
    [ "$code" = "200" ] && break
    sleep 3
  done
  if [ "$code" = "200" ]; then printf '  ok    %s\n' "$name"; else printf '  FAIL  %s (HTTP %s)\n' "$name" "$code"; fail=1; fi
}

# Each formatter reads the JSON document from argv[1].
read -r -d '' PY_UP <<'PY'
import json, sys
res = json.loads(sys.argv[1])['data']['result']
rows = sorted((r['metric'].get('job', ''), r['metric'].get('instance_name') or r['metric'].get('metro') or r['metric'].get('instance', ''), r['value'][1]) for r in res)
for job, target, value in rows:
    print('  %s  %-10s %s' % ('ok  ' if value == '1' else 'DOWN', job, target))
print('  %d/%d targets up' % (sum(1 for r in rows if r[2] == '1'), len(rows)))
PY

read -r -d '' PY_RULES <<'PY'
import json, sys
for g in json.loads(sys.argv[1])['data']['groups']:
    bad = [r['name'] for r in g['rules'] if r.get('health') not in ('ok', 'unknown', None)]
    errors = [r.get('lastError') for r in g['rules'] if r.get('lastError')]
    print('  %-20s rules=%-3d last_eval=%s unhealthy=%s' % (g['name'], len(g['rules']), g.get('lastEvaluation', '')[:19], bad or 'none'))
    for e in errors[:3]:
        print('      error: %s' % e)
PY

read -r -d '' PY_ALERTS <<'PY'
import json, sys, collections
alerts = json.loads(sys.argv[1])['data']['alerts']
counts = collections.Counter((a['labels'].get('alertname'), a['state']) for a in alerts)
for (name, state), n in sorted(counts.items()):
    print('  %-32s %-8s x%d' % (name, state, n))
if not counts:
    print('  none')
PY

read -r -d '' PY_SCALAR <<'PY'
import json, sys
res = json.loads(sys.argv[1])['data']['result']
print(res[0]['value'][1] if res else 0)
PY

echo "Readiness"
ready "mimir   /ready"       "$MIMIR/ready"
ready "loki    /ready"       "$LOKI/ready"
ready "grafana /api/health"  "$GRAFANA/api/health"
ready "alloy   /-/ready"     "$ALLOY/-/ready"

echo
echo "Scrape targets (up by job)"
python3 -I -c "$PY_UP" "$(curl -s --max-time 10 -G "$MIMIR/prometheus/api/v1/query" --data-urlencode 'query=up')"

echo
echo "Rule groups (Mimir ruler)"
python3 -I -c "$PY_RULES" "$(curl -s --max-time 10 "$MIMIR/prometheus/api/v1/rules")"

echo
echo "Alerts (state per alertname)"
python3 -I -c "$PY_ALERTS" "$(curl -s --max-time 10 "$MIMIR/prometheus/api/v1/alerts")"

echo
echo "Logs (Loki, last 15 minutes)"
for sel in '{source="unikraft-console"}' '{source="alertmanager"}'; do
  n=$(python3 -I -c "$PY_SCALAR" "$(curl -s --max-time 10 -G "$LOKI/loki/api/v1/query" --data-urlencode "query=sum(count_over_time(${sel}[15m]))")")
  printf '  %-30s %s lines\n' "$sel" "$n"
done

exit $fail
