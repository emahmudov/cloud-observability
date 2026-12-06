#!/usr/bin/env python3
"""Generate the Grafana dashboards of the Unikraft Cloud observability stack.

Dashboards as code: this script is the source of truth and writes
grafana/dashboards/<uid>.json, which Grafana provisions read-only into the
folder "Unikraft Cloud". Run it with `make dashboards` after any change.

Conventions
- Data sources are referenced by fixed uid: mimir, loki.
- Platform metrics carry only instance_uuid; names come from the bridge:
  `* on (instance_uuid) group_left (instance_name) ukc_instance_info`.
- Variables: metro and instance (instance_name), both multi-value with All.
"""
from __future__ import annotations

import json
import pathlib

OUT_DIR = pathlib.Path(__file__).resolve().parent.parent / "grafana" / "dashboards"

MIMIR = {"type": "prometheus", "uid": "mimir"}
LOKI = {"type": "loki", "uid": "loki"}

SLO_TARGET = 0.99
ERROR_BUDGET = round(1 - SLO_TARGET, 4)          # 0.01
FAST_BURN, SLOW_BURN = 14.4, 6
SLI = "metro_instance_uuid:instance_wakeup_sli:ratio_rate{w}"
OBJECTIVE = "metro:instance_wakeup_slo_objective:seconds"   # one series per metro, value in s

# Right-hand side of every name join. max by () guarantees one series per uuid.
INFO = 'max by (instance_uuid, instance_name) (ukc_instance_info{metro=~"$metro", instance_name=~"$instance"})'
NAMED = " * on (instance_uuid) group_left (instance_name) " + INFO
SEL = '{job="instances", metro=~"$metro"}'


# --------------------------------------------------------------------------- layout
class Layout:
    """Places panels left to right on the 24-column grid, wrapping rows."""

    def __init__(self) -> None:
        self.panels: list[dict] = []
        self.next_id = 1
        self.x = self.y = self.row_h = 0

    def _new_line(self) -> None:
        if self.x:
            self.y += self.row_h
            self.x = self.row_h = 0

    def row(self, title: str) -> None:
        self._new_line()
        self.panels.append({"type": "row", "title": title, "id": self.next_id, "collapsed": False,
                            "gridPos": {"h": 1, "w": 24, "x": 0, "y": self.y}, "panels": []})
        self.next_id += 1
        self.y += 1

    def add(self, panel: dict, w: int, h: int) -> None:
        if self.x + w > 24:
            self._new_line()
        panel["id"] = self.next_id
        panel["gridPos"] = {"h": h, "w": w, "x": self.x, "y": self.y}
        self.next_id += 1
        self.x += w
        self.row_h = max(self.row_h, h)
        self.panels.append(panel)


# --------------------------------------------------------------------------- targets
def prom(expr: str, legend: str = "__auto", ref: str = "A", instant: bool = False,
         fmt: str = "time_series", interval: str | None = None) -> dict:
    t = {"datasource": MIMIR, "refId": ref, "expr": expr, "legendFormat": legend,
         "range": not instant, "instant": instant, "format": fmt, "editorMode": "code"}
    if interval:
        t["interval"] = interval
    return t


def loki(expr: str, ref: str = "A") -> dict:
    return {"datasource": LOKI, "refId": ref, "expr": expr, "queryType": "range", "editorMode": "code"}


def refs(*targets: dict) -> list[dict]:
    for i, t in enumerate(targets):
        t["refId"] = chr(ord("A") + i)
    return list(targets)


def steps(*pairs) -> dict:
    """steps(("red", None), ("green", 0.99)) -> absolute thresholds."""
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for c, v in pairs]}


# --------------------------------------------------------------------------- panels
def timeseries(title: str, targets: list[dict], unit: str = "short", description: str = "",
               stack: bool = False, thresholds: dict | None = None, threshold_style: str = "off",
               min_: float | None = None, decimals: int | None = None, fill: int = 10,
               draw: str = "line", overrides: list | None = None, interval: str | None = None,
               axis_label: str = "", log_scale: bool = False) -> dict:
    custom = {
        "drawStyle": draw, "lineInterpolation": "linear", "lineWidth": 1, "fillOpacity": fill,
        "gradientMode": "none", "showPoints": "never", "pointSize": 4, "spanNulls": False,
        "stacking": {"mode": "normal" if stack else "none", "group": "A"},
        "axisPlacement": "auto", "axisLabel": axis_label, "axisSoftMin": 0 if min_ is None else min_,
        "scaleDistribution": {"type": "log", "log": 2} if log_scale else {"type": "linear"},
        "thresholdsStyle": {"mode": threshold_style}, "barAlignment": 0,
        "hideFrom": {"legend": False, "tooltip": False, "viz": False},
    }
    defaults = {"unit": unit, "custom": custom, "color": {"mode": "palette-classic"},
                "thresholds": thresholds or steps(("green", None))}
    if decimals is not None:
        defaults["decimals"] = decimals
    if min_ is not None:
        defaults["min"] = min_
    p = {"type": "timeseries", "title": title, "description": description, "datasource": MIMIR,
         "targets": targets, "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
         "options": {"legend": {"displayMode": "table", "placement": "bottom", "showLegend": True,
                                "calcs": ["mean", "max", "lastNotNull"]},
                     "tooltip": {"mode": "multi", "sort": "desc"}}}
    if interval:
        p["interval"] = interval
    return p


def stat(title: str, targets: list[dict], unit: str, thresholds: dict, description: str = "",
         decimals: int | None = None, color_mode: str = "background", graph: str = "area",
         mappings: list | None = None, fixed_color: str | None = None, text_mode: str = "value_and_name") -> dict:
    defaults = {"unit": unit, "thresholds": thresholds, "mappings": mappings or [],
                "color": {"mode": "fixed", "fixedColor": fixed_color} if fixed_color else {"mode": "thresholds"}}
    if decimals is not None:
        defaults["decimals"] = decimals
    return {"type": "stat", "title": title, "description": description, "datasource": MIMIR,
            "targets": targets, "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "colorMode": color_mode, "graphMode": graph, "justifyMode": "auto",
                        "textMode": text_mode, "orientation": "auto", "wideLayout": True,
                        "showPercentChange": False}}


def table(title: str, targets: list[dict], exclude: list[str], rename: dict | None = None,
          description: str = "", order: dict | None = None) -> dict:
    return {"type": "table", "title": title, "description": description, "datasource": MIMIR,
            "targets": targets,
            "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"},
                                                    "filterable": True}}, "overrides": []},
            "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}},
            "transformations": [{"id": "organize", "options": {
                "excludeByName": {k: True for k in exclude}, "renameByName": rename or {},
                "indexByName": order or {}}}]}


def logs(title: str, expr: str, description: str = "") -> dict:
    return {"type": "logs", "title": title, "description": description, "datasource": LOKI,
            "targets": [loki(expr)],
            "options": {"showTime": True, "showLabels": False, "showCommonLabels": False,
                        "wrapLogMessage": True, "prettifyLogMessage": False, "enableLogDetails": True,
                        "sortOrder": "Descending", "dedupStrategy": "none", "enableInfiniteScrolling": False}}


def heatmap(title: str, targets: list[dict], description: str = "", interval: str = "1m") -> dict:
    return {"type": "heatmap", "title": title, "description": description, "datasource": MIMIR,
            "targets": targets, "interval": interval,
            "fieldConfig": {"defaults": {"custom": {"hideFrom": {"legend": False, "tooltip": False, "viz": False},
                                                    "scaleDistribution": {"type": "linear"}}},
                            "overrides": []},
            "options": {"calculate": False, "cellGap": 1, "cellValues": {"unit": "short"},
                        "color": {"mode": "scheme", "scheme": "Oranges", "steps": 64, "exponent": 0.5,
                                  "fill": "dark-orange", "reverse": False, "scale": "exponential"},
                        "exemplars": {"color": "rgba(255,0,255,0.7)"},
                        "filterValues": {"le": 1e-9},
                        "legend": {"show": True},
                        "rowsFrame": {"layout": "auto", "value": "wakeups"},
                        "tooltip": {"mode": "single", "yHistogram": True, "showColorScale": False},
                        "yAxis": {"axisPlacement": "left", "unit": "s", "reverse": False, "decimals": 3}}}


def state_timeline(title: str, targets: list[dict], mappings: list, description: str = "") -> dict:
    return {"type": "state-timeline", "title": title, "description": description, "datasource": MIMIR,
            "targets": targets,
            # Fixed colour mode: with "thresholds" Grafana 13 colours and labels the bars by
            # threshold range ("-∞+") and ignores the value mappings.
            "fieldConfig": {"defaults": {"mappings": mappings, "color": {"mode": "fixed", "fixedColor": "text"},
                                         "custom": {"fillOpacity": 80, "lineWidth": 0}},
                            "overrides": []},
            "options": {"mergeValues": True, "showValue": "auto", "alignValue": "left", "rowHeight": 0.85,
                        "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                        "tooltip": {"mode": "single", "sort": "none"}}}


def value_map(pairs: list[tuple]) -> list[dict]:
    return [{"type": "value", "options": {str(v): {"text": t, "color": c, "index": i}
                                          for i, (v, t, c) in enumerate(pairs)}}]


# --------------------------------------------------------------------------- dashboard
def variable(name: str, label: str, query: str) -> dict:
    return {"name": name, "label": label, "type": "query", "datasource": MIMIR,
            "query": {"query": query, "refId": f"{name}-query"}, "definition": query,
            "refresh": 2, "sort": 1, "multi": True, "includeAll": True, "regex": "", "hide": 0,
            "current": {"selected": True, "text": ["All"], "value": ["$__all"]}, "options": []}


VARIABLES = [
    variable("metro", "Metro", "label_values(ukc_instance_info, metro)"),
    variable("instance", "Instance", 'label_values(ukc_instance_info{metro=~"$metro"}, instance_name)'),
]


def dashboard(uid: str, title: str, description: str, layout: Layout, variables: list[dict]) -> dict:
    return {
        "uid": uid, "title": title, "description": description,
        "tags": ["unikraft", "observability"], "timezone": "browser", "editable": False,
        "graphTooltip": 1, "refresh": "30s", "time": {"from": "now-3h", "to": "now"},
        "timepicker": {"refresh_intervals": ["15s", "30s", "1m", "5m", "15m", "1h"]},
        "schemaVersion": 41, "version": 1, "fiscalYearStartMonth": 0, "liveNow": False,
        "weekStart": "",
        "annotations": {"list": [{"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                                  "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
                                  "name": "Annotations & Alerts", "type": "dashboard"}]},
        "links": [{"title": "Unikraft Cloud dashboards", "type": "dashboards", "tags": ["unikraft"],
                   "asDropdown": True, "includeVars": True, "keepTime": True, "icon": "external link",
                   "targetBlank": False, "tooltip": "", "url": ""}],
        "templating": {"list": variables},
        "panels": layout.panels,
    }


# Objective series drawn as dashed red reference lines.
OBJECTIVE_LINE = {"matcher": {"id": "byRegexp", "options": "^objective .*"},
                  "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": "red"}},
                                 {"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}},
                                 {"id": "custom.fillOpacity", "value": 0},
                                 {"id": "custom.lineWidth", "value": 2}]}


# --------------------------------------------------------------------------- 1. Wakeup SLO
def wakeup_slo() -> dict:
    L = Layout()
    L.row(f"Service level: {SLO_TARGET:.0%} of wakeups within the objective of their metro")
    L.add(stat("Wakeup SLI, last 1h (share within objective)",
               [prom(SLI.format(w="1h") + '{metro=~"$metro"}' + NAMED, "{{instance_name}}")],
               "percentunit", steps(("red", None), ("green", SLO_TARGET)), decimals=2,
               description="Share of wakeups in the last hour that completed within the objective "
                           "of their metro (the bucket of instance_wakeup_latency_seconds at the "
                           "objective edge). Target 99 %. Empty when an instance had no wakeups "
                           "in the hour, or when its metro has no objective."), 5, 5)
    L.add(stat("Objective per metro",
               [prom(OBJECTIVE + '{metro=~"$metro"}', "{{metro}}")],
               "s", steps(("blue", None)), decimals=0, color_mode="value", fixed_color="blue", graph="none",
               description="Wakeup objectives are data: the recording rule "
                           "metro:instance_wakeup_slo_objective:seconds has one line per metro, set "
                           "from the measured baseline. A metro with wakeups but no line raises "
                           "UnikraftWakeupObjectiveMissing."), 4, 5)
    L.add(stat("Error-budget burn rate, 1h",
               [prom(f"(1 - {SLI.format(w='1h')}{{metro=~\"$metro\"}}) / {ERROR_BUDGET}" + NAMED, "{{instance_name}}")],
               "none", steps(("green", None), ("orange", SLOW_BURN), ("red", FAST_BURN)), decimals=2,
               description="How many times faster than sustainable the 1 % error budget is spent. "
                           "1 = exactly on budget; 6 sustained = ticket; 14.4 sustained = page."), 5, 5)
    L.add(stat("Wakeups per minute (5m rate)",
               [prom("metro_instance_uuid:instance_wakeups:rate5m{metro=~\"$metro\"} * 60" + NAMED, "{{instance_name}}")],
               "none", steps(("blue", None)), decimals=1, color_mode="value", fixed_color="blue",
               description="Scale-to-zero wakeups per minute, from instance_wakeup_latency_seconds_count."), 5, 5)
    L.add(stat("Probe success, last 1h",
               [prom('avg by (instance_name) (avg_over_time(probe_success{job="blackbox", metro=~"$metro", instance_name=~"$instance"}[1h]))',
                     "{{instance_name}}")],
               "percentunit", steps(("red", None), ("orange", 0.8), ("green", 0.99)), decimals=2,
               description="Share of blackbox HTTPS probes (every 15 s, from this laptop) that returned 2xx."), 5, 5)

    L.row("Wakeup latency")
    L.add(timeseries("Wakeup latency p50 / p95 / p99 (5m)",
                     refs(prom("metro_instance_uuid:instance_wakeup_latency_seconds:p50_rate5m{metro=~\"$metro\"}" + NAMED, "{{instance_name}} p50"),
                          prom("metro_instance_uuid:instance_wakeup_latency_seconds:p95_rate5m{metro=~\"$metro\"}" + NAMED, "{{instance_name}} p95"),
                          prom("metro_instance_uuid:instance_wakeup_latency_seconds:p99_rate5m{metro=~\"$metro\"}" + NAMED, "{{instance_name}} p99"),
                          prom(OBJECTIVE + '{metro=~"$metro"}', "objective {{metro}}")),
                     unit="s", decimals=3, overrides=[OBJECTIVE_LINE],
                     description="Quantiles interpolated inside power-of-two buckets, so a value between "
                                 "two bucket edges is an estimate. The dashed red lines are the objectives "
                                 "of the selected metros."), 12, 9)
    L.add(heatmap("Wakeup latency distribution",
                  [prom('sum by (le) (increase(instance_wakeup_latency_seconds_bucket{job="instances", metro=~"$metro"}[$__interval])'
                        + NAMED + ")", "{{le}}", fmt="heatmap", interval="1m")],
                  description="Wakeups per latency bucket in each interval (selected instances)."), 12, 9)

    L.row("Error budget")
    burn = [prom(f"(1 - {SLI.format(w=w)}{{metro=~\"$metro\"}}) / {ERROR_BUDGET}" + NAMED, f"{{{{instance_name}}}} {w}")
            for w in ("5m", "30m", "1h", "6h")]
    L.add(timeseries("Burn rate by window",
                     refs(*burn), unit="none", decimals=2, fill=0,
                     thresholds=steps(("green", None), ("orange", SLOW_BURN), ("red", FAST_BURN)), threshold_style="line",
                     description="Fast burn pages when both 1h and 5m exceed 14.4; slow burn tickets "
                                 "when both 6h and 30m exceed 6."), 12, 9)
    L.add(timeseries("ERR lines per start (5m)",
                     [prom('sum by (instance_name) (increase(loki_process_custom_console_errors_total{source="unikraft-console", metro=~"$metro", instance_name=~"$instance"}[5m]))'
                           ' / sum by (instance_name) (increase(instance_start_count{job="instances", metro=~"$metro"}[5m])' + NAMED + ")",
                           "{{instance_name}}")],
                     unit="none", decimals=1, fill=0,
                     description="Console lines at level ERR divided by instance starts. Measured on the night "
                                 "of 5 to 6 December 2026: a stateless boot logs three virtio ERR lines (libvirtio_bus, "
                                 "libvirtio_mmio) and a stateful resume logs three libukp startdata ERR "
                                 "lines, so a steady 3 is the baseline; a change means new errors."), 12, 9)

    L.row("Synthetic probes (blackbox, from the laptop)")
    L.add(timeseries("Probe duration per target",
                     [prom('probe_duration_seconds{job="blackbox", metro=~"$metro", instance_name=~"$instance"}',
                           "{{instance_name}} ({{s2z_mode}})")],
                     unit="s", decimals=3, fill=0,
                     description="Whole probe: DNS, TCP, TLS, wakeup and the HTTP response, measured "
                                 "from this laptop, so the network path is included."), 24, 8)
    phases = timeseries("Probe phases: $instance",
                        [prom('sum by (phase) (probe_http_duration_seconds{job="blackbox", instance_name=~"$instance"})', "{{phase}}")],
                        unit="s", decimals=3, stack=True, fill=60,
                        description="Where probe time goes: resolve, connect, tls, processing (wait for "
                                    "the first byte, which includes the wakeup) and transfer.")
    phases["repeat"] = "instance"
    phases["repeatDirection"] = "h"
    phases["maxPerRow"] = 3
    L.add(phases, 8, 8)

    L.row("Inventory and console")
    L.add(table("Instances",
                [prom('ukc_instance_info{metro=~"$metro", instance_name=~"$instance"}', instant=True, fmt="table")],
                exclude=["Time", "Value", "__name__", "job", "instance"],
                rename={"instance_name": "name", "instance_uuid": "uuid", "s2z_policy": "scale-to-zero",
                        "s2z_stateful": "stateful", "memory_mb": "memory (MB)"},
                order={"metro": 0, "instance_name": 1, "instance_uuid": 2, "s2z_policy": 3, "s2z_stateful": 4,
                       "memory_mb": 5, "image": 6},
                description="From the instances API via ukc-bridge (ukc_instance_info)."), 24, 6)
    L.add(logs("Console output",
               '{source="unikraft-console", metro=~"$metro", instance_name=~"$instance"}',
               description="Unikernel console lines shipped by ukc-bridge. The console has no wall clock: "
                           "timestamps are the time the bridge read the line. Open a line for its "
                           "structured metadata (instance_uuid, component)."), 24, 12)
    return dashboard("ukc-wakeup-slo", "Unikraft Cloud · Wakeup SLO",
                     "Scale-to-zero wakeup latency SLO (99 % of wakeups within the objective of their metro), "
                     "synthetic probes and console logs.",
                     L, VARIABLES)


# --------------------------------------------------------------------------- 2. Fleet
STATE_MAP = value_map([
    (0, "stopped", "red"), (1, "starting", "yellow"), (2, "running", "green"), (3, "draining", "orange"),
    (4, "stopping", "orange"), (5, "standby", "blue"), (6, "template", "purple"), (7, "deleted", "dark-red"),
])


def fleet() -> dict:
    L = Layout()
    L.row("State")
    L.add(stat("Instances by state",
               [prom('count by (state) (ukc_instance_state{metro=~"$metro", instance_name=~"$instance"})', "{{state}}", instant=True)],
               "none", steps(("blue", None)), color_mode="value", graph="none", fixed_color="blue",
               description="Current state from the instances API (ukc_instance_state)."), 8, 7)
    L.add(state_timeline("Instance state over time (sampled every 15 s)",
                         [prom("max by (instance_name) (instance_state" + SEL + NAMED + ")", "{{instance_name}}")],
                         STATE_MAP,
                         description="instance_state from the metrics API. Wakeups shorter than the 15 s "
                                     "scrape interval are invisible here; see starts per hour."), 16, 7)

    L.row("Resources")
    L.add(timeseries("Memory RSS", [prom("instance_rss_bytes" + SEL + NAMED, "{{instance_name}}")],
                     unit="bytes", fill=0, description="Resident memory reported by the platform; 0 while in standby."), 8, 8)
    L.add(timeseries("CPU usage", [prom("rate(instance_cpu_time_s" + SEL + "[$__rate_interval])" + NAMED, "{{instance_name}}")],
                     unit="short", decimals=4, fill=0, axis_label="CPU cores",
                     description="CPU seconds per second. instance_cpu_time_s restarts at 0 with each start; "
                                 "rate() treats that as a counter reset."), 8, 8)
    L.add(timeseries("Network throughput (tx below zero)",
                     refs(prom("rate(instance_rx_bytes" + SEL + "[$__rate_interval])" + NAMED, "{{instance_name}} rx"),
                          prom("rate(instance_tx_bytes" + SEL + "[$__rate_interval])" + NAMED, "{{instance_name}} tx")),
                     unit="Bps", fill=0,
                     overrides=[{"matcher": {"id": "byRegexp", "options": ".* tx$"},
                                 "properties": [{"id": "custom.transform", "value": "negative-Y"}]}]), 8, 8)

    L.row("Traffic")
    L.add(timeseries("Connections, active requests, queued requests",
                     refs(prom("instance_nconns" + SEL + NAMED, "{{instance_name}} connections"),
                          prom("instance_nreqs" + SEL + NAMED, "{{instance_name}} requests"),
                          prom("instance_nqueued" + SEL + NAMED, "{{instance_name}} queued")),
                     unit="short", fill=0, description="Gauges sampled every 15 s."), 12, 8)
    L.add(timeseries("Requests per minute",
                     [prom("rate(instance_ntotal" + SEL + "[$__rate_interval]) * 60" + NAMED, "{{instance_name}}")],
                     unit="short", decimals=1, fill=0, description="From the instance_ntotal counter."), 12, 8)

    L.row("Lifecycle and cost")
    L.add(timeseries("Boot time and network setup time (last start)",
                     refs(prom("instance_boot_time_s" + SEL + NAMED, "{{instance_name}} boot"),
                          prom("instance_net_time_s" + SEL + NAMED, "{{instance_name}} network")),
                     unit="s", decimals=3, fill=0,
                     description="Platform-reported duration of the last boot and of its network setup."), 8, 8)
    L.add(timeseries("Starts per hour",
                     [prom("increase(instance_start_count" + SEL + "[1h])" + NAMED, "{{instance_name}}")],
                     unit="short", decimals=0, fill=0,
                     description="Each scale-to-zero wakeup of a stateless instance is a start."), 8, 8)
    L.add(timeseries("Memory-time per hour (cost proxy)",
                     [prom("increase(instance_mem_mb_s" + SEL + "[1h]) / 1024" + NAMED, "{{instance_name}}")],
                     unit="suffix: GiB·s", decimals=1, fill=0,
                     description="instance_mem_mb_s grows by the configured memory (MB) for every second "
                                 "the instance runs. Shown as GiB-seconds per hour."), 8, 8)
    return dashboard("ukc-fleet", "Unikraft Cloud · Fleet",
                     "State, resources, traffic and lifecycle of every Unikraft Cloud instance.",
                     L, VARIABLES)


# --------------------------------------------------------------------------- 3. Stack health
def stack() -> dict:
    L = Layout()
    L.row("Scrape targets")
    L.add(stat("Targets up (min per job)", [prom("min by (job) (up)", "{{job}}")], "none",
               steps(("red", None), ("green", 1)), graph="none",
               mappings=value_map([(0, "DOWN", "red"), (1, "UP", "green")]),
               description="up per scrape job; one DOWN target turns the job red."), 12, 6)
    L.add(timeseries("Scrape duration, job instances",
                     [prom('scrape_duration_seconds{job="instances"}', "{{metro}}")],
                     unit="s", decimals=3, fill=0,
                     description="Time to fetch /v1/instances/metrics per metro (from Docker on this laptop)."), 12, 6)

    L.row("Ingestion")
    L.add(timeseries("Mimir received samples per second",
                     [prom("sum(rate(cortex_distributor_received_samples_total[$__rate_interval]))", "samples/s")],
                     unit="short", fill=10), 8, 8)
    L.add(timeseries("Loki received lines per second",
                     [prom("sum(rate(loki_distributor_lines_received_total[$__rate_interval]))", "lines/s")],
                     unit="short", decimals=2, fill=10), 8, 8)
    L.add(timeseries("Alloy remote write",
                     refs(prom("sum(rate(prometheus_remote_storage_samples_total[$__rate_interval]))", "sent/s"),
                          prom("sum(rate(prometheus_remote_storage_samples_failed_total[$__rate_interval]))", "failed/s")),
                     unit="short", fill=0,
                     overrides=[{"matcher": {"id": "byName", "options": "failed/s"},
                                 "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": "red"}}]}]), 8, 8)

    L.row("ukc-bridge")
    L.add(timeseries("Unikraft API requests by code",
                     [prom("sum by (metro, endpoint, code) (rate(ukc_bridge_api_requests_total[$__rate_interval]))",
                           "{{metro}} {{endpoint}} {{code}}")],
                     unit="reqps", fill=0), 10, 8)
    L.add(timeseries("Console lines shipped per minute",
                     [prom("sum by (metro) (rate(ukc_bridge_log_lines_total[$__rate_interval])) * 60", "{{metro}}")],
                     unit="short", decimals=1, fill=0), 8, 8)
    L.add(stat("Last full inventory poll (age)",
               [prom("time() - ukc_bridge_last_success_timestamp_seconds", "age")],
               "s", steps(("green", None), ("orange", 60), ("red", 120)), decimals=0, graph="none",
               description="Seconds since every metro's instance list last succeeded. UkcBridgeStale fires above 120 s."), 6, 8)

    L.row("Alerts")
    L.add(table("Firing alerts",
                [prom('ALERTS{alertstate="firing"}', instant=True, fmt="table")],
                exclude=["Time", "Value", "__name__", "alertstate"],
                order={"alertname": 0, "severity": 1, "metro": 2},
                description="ALERTS series written by the Mimir ruler."), 24, 7)
    L.add(logs("Alert notifications received by the bridge", '{source="alertmanager"}',
               description="Every Alertmanager webhook notification, one logfmt line per alert. "
                           "The Watchdog heartbeat arrives on the heartbeat route every five to six minutes."), 24, 10)
    return dashboard("ukc-stack", "Observability stack · Health",
                     "Health of the local LGTM stack: scrapes, ingestion, remote write, bridge and alerts.",
                     L, [])


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for board in (wakeup_slo(), fleet(), stack()):
        path = OUT_DIR / f"{board['uid']}.json"
        path.write_text(json.dumps(board, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {path.relative_to(OUT_DIR.parent.parent)} ({len(board['panels'])} panels)")


if __name__ == "__main__":
    main()
