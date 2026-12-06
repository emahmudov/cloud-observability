#!/usr/bin/env python3
"""Export the series the dashboards use from Mimir as OpenMetrics text.

promtool turns the file into Prometheus TSDB blocks, which go onto the volume of
the frozen Prometheus on Unikraft Cloud:

    python3 unikraft/export_tsdb.py --start 2026-12-05T22:10:00Z --out data.om
    docker run --rm -v "$PWD":/w -w /w --entrypoint /bin/promtool \
        prom/prometheus:v3.1.0 tsdb create-blocks-from openmetrics data.om blocks
"""
import argparse
import collections
import datetime
import json
import urllib.parse
import urllib.request

SELECTORS = [
    '{job=~"instances|blackbox|bridge"}',   # platform metrics, probes, inventory
    '{__name__=~".+", job=""}',             # recording rules and ALERTS
    "up", "scrape_duration_seconds",
    "cortex_distributor_received_samples_total", "loki_distributor_lines_received_total",
    "prometheus_remote_storage_samples_total", "prometheus_remote_storage_samples_failed_total",
    "loki_process_custom_console_errors_total",
]


def ts(value: str) -> int:
    return int(datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mimir", default="http://127.0.0.1:9009/prometheus")
    ap.add_argument("--start", required=True, help="UTC, for example 2026-12-05T22:10:00Z")
    ap.add_argument("--end", help="UTC; defaults to now")
    ap.add_argument("--out", default="data.om")
    a = ap.parse_args()
    start = ts(a.start)
    end = ts(a.end) if a.end else int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    series: dict = collections.defaultdict(dict)
    for sel in SELECTORS:
        t = start
        while t < end:
            t2 = min(t + 7200, end)
            q = urllib.parse.urlencode({"query": f"{sel}[{t2 - t}s]", "time": t2})
            r = json.load(urllib.request.urlopen(f"{a.mimir}/api/v1/query?{q}"))
            if r.get("status") != "success":
                raise SystemExit(f"query failed for {sel}: {r}")
            for s in r["data"]["result"]:
                series[tuple(sorted(s["metric"].items()))].update({float(x): y for x, y in s["values"]})
            t = t2
    families: dict = collections.defaultdict(list)
    for key, values in series.items():
        labels = dict(key)
        name = labels.pop("__name__")
        families[name].append((labels, values))
    n = 0
    with open(a.out, "w") as f:
        for name in sorted(families):
            f.write(f"# TYPE {name} unknown\n")
            for labels, values in families[name]:
                lab = ",".join(f'{k}="{esc(v)}"' for k, v in sorted(labels.items()))
                for t in sorted(values):
                    f.write(f"{name}{{{lab}}} {values[t]} {t:.3f}\n")
                    n += 1
        f.write("# EOF\n")
    print(f"{len(series)} series, {n} samples, {len(families)} families -> {a.out}")


if __name__ == "__main__":
    main()
