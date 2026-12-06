#!/usr/bin/env python3
"""ukc-bridge: Unikraft Cloud inventory, console logs and alert webhooks.

One process, Python standard library only. It does three jobs:

1. Every POLL_INTERVAL_SECONDS it lists the instances of every metro and exports
   them on :8080/metrics as ukc_instance_info and ukc_instance_state, so that the
   platform metrics (labelled only with instance_uuid) can be joined to names.
2. It tails the console log of each instance by byte offset and pushes complete
   lines to a Loki push endpoint (Grafana Alloy's loki.source.api), with the
   stream labels {source="unikraft-console", metro, instance_name} and the
   instance UUID as structured metadata. Read positions are saved in
   STATE_DIR/cursors.json once the lines are delivered, so a restart neither
   loses nor repeats lines.
3. It receives Alertmanager webhooks on POST /alerts/page and /alerts/ticket,
   prints one logfmt line per alert and pushes the same line to Loki with the
   labels {source="alertmanager", route, status}.

The API token is read from a file (a Docker secret) for every request. It is
never logged: errors report only the endpoint and the HTTP status code.
"""
from __future__ import annotations

import base64
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

METROS = [m.strip() for m in os.environ.get("UKC_METROS", "dal,fra,sfo,sin,was").split(",") if m.strip()]
API_URL_TEMPLATE = os.environ.get("UKC_API_URL_TEMPLATE", "https://api.{metro}.unikraft.cloud")
TOKEN_PATH = os.environ.get("UKC_TOKEN_PATH", "/run/secrets/ukc_token")
LOKI_PUSH_URL = os.environ.get("LOKI_PUSH_URL", "http://alloy:3500/loki/api/v1/push")
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL_SECONDS", "15"))
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8080"))
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT_SECONDS", "10"))
STATE_DIR = os.environ.get("STATE_DIR", "/var/lib/ukc-bridge")
CURSOR_FILE = os.path.join(STATE_DIR, "cursors.json")

LOG_CHUNK_BYTES = 16383          # the log API rejects limit > 16383
LOG_INITIAL_BACKLOG = 65536      # bytes of history read when an instance is first seen
LOG_MAX_CHUNKS_PER_CYCLE = 8     # bound the catch-up work of one poll cycle
MAX_LINE_BYTES = 16384           # an unterminated line longer than this is flushed as is
MAX_PENDING_LINES = 20000        # bound on lines kept in memory while Loki is unreachable
MAX_WEBHOOK_BYTES = 1048576
USER_AGENT = "ukc-bridge/1.0"

STOP = threading.Event()


# --------------------------------------------------------------------------- logging
def _q(value: object) -> str:
    """Quote a logfmt value when needed."""
    s = str(value)
    if s == "" or any(c in s for c in ' "=\t\n\r\\'):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + '"'
    return s


def _ts() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now % 1 * 1000):03d}Z"


def log(level: str, msg: str, **fields: object) -> None:
    parts = [f"ts={_ts()}", f"level={level}", f"msg={_q(msg)}"]
    parts.extend(f"{k}={_q(v)}" for k, v in fields.items())
    print(" ".join(parts), flush=True)


# --------------------------------------------------------------------------- metrics
def _esc(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(labels: dict) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items()) + "}"


class Metrics:
    """A tiny thread-safe registry rendered in the Prometheus text format."""

    HELP = {
        "ukc_instance_info": ("gauge", "Unikraft Cloud instance metadata from the instances API; the value is always 1."),
        "ukc_instance_state": ("gauge", "Current state of a Unikraft Cloud instance as a label; the value is always 1."),
        "ukc_bridge_api_requests_total": ("counter", "Requests made to the Unikraft Cloud API by endpoint and HTTP status code."),
        "ukc_bridge_log_lines_total": ("counter", "Console log lines delivered to the Loki push endpoint."),
        "ukc_bridge_log_bytes_skipped_total": ("counter", "Console log bytes lost because the platform log buffer moved past the read cursor."),
        "ukc_bridge_log_resets_total": ("counter", "Times an instance console log was shorter than the read cursor (log reset)."),
        "ukc_bridge_loki_push_failures_total": ("counter", "Failed pushes to the Loki endpoint by HTTP status code."),
        "ukc_bridge_loki_lines_dropped_total": ("counter", "Lines dropped because they could not be delivered to Loki."),
        "ukc_bridge_alert_notifications_total": ("counter", "Alertmanager notifications received, per alert, by route and status."),
        "ukc_bridge_last_success_timestamp_seconds": ("gauge", "Unix time of the last poll cycle in which every metro's instance list succeeded."),
        "ukc_bridge_metro_last_success_timestamp_seconds": ("gauge", "Unix time of the last successful instance list per metro."),
        "ukc_bridge_poll_duration_seconds": ("gauge", "Duration of the last poll cycle."),
        "ukc_bridge_structured_metadata_enabled": ("gauge", "1 when instance_uuid is sent as Loki structured metadata, 0 after falling back to a label."),
    }

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.values: dict[str, dict[tuple, float]] = {name: {} for name in self.HELP}
        self.inventory: dict[str, list[dict]] = {}

    def inc(self, name: str, labels: dict, value: float = 1.0) -> None:
        key = tuple(labels.items())
        with self.lock:
            series = self.values[name]
            series[key] = series.get(key, 0.0) + value

    def set(self, name: str, labels: dict, value: float) -> None:
        with self.lock:
            self.values[name][tuple(labels.items())] = value

    def set_inventory(self, metro: str, instances: list[dict]) -> None:
        with self.lock:
            self.inventory[metro] = instances

    def render(self) -> str:
        out: list[str] = []
        with self.lock:
            info, state = [], []
            for metro in sorted(self.inventory):
                for inst in self.inventory[metro]:
                    uuid = inst.get("uuid") or ""
                    name = inst.get("name") or uuid
                    s2z = inst.get("scale_to_zero") or {}
                    policy = (s2z.get("policy") or "on") if s2z.get("enabled") else "off"
                    info.append({
                        "metro": metro,
                        "instance_uuid": uuid,
                        "instance_name": name,
                        "image": inst.get("image") or "",
                        "s2z_policy": policy,
                        "s2z_stateful": "true" if s2z.get("stateful") else "false",
                        "memory_mb": inst.get("memory_mb", ""),
                    })
                    state.append({"metro": metro, "instance_uuid": uuid, "instance_name": name, "state": inst.get("state") or "unknown"})
            for name, rows in (("ukc_instance_info", info), ("ukc_instance_state", state)):
                kind, text = self.HELP[name]
                out.append(f"# HELP {name} {text}")
                out.append(f"# TYPE {name} {kind}")
                out.extend(f"{name}{_labels(r)} 1" for r in rows)
            for name, series in self.values.items():
                kind, text = self.HELP[name]
                out.append(f"# HELP {name} {text}")
                out.append(f"# TYPE {name} {kind}")
                for key, value in sorted(series.items()):
                    out.append(f"{name}{_labels(dict(key))} {value:.17g}")
        return "\n".join(out) + "\n"


METRICS = Metrics()


# --------------------------------------------------------------------------- Unikraft API
class ApiError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class UkcApi:
    def __init__(self, token_path: str) -> None:
        self.token_path = token_path

    def _token(self) -> str:
        with open(self.token_path, "r", encoding="utf-8") as fh:
            return fh.read().strip()

    def get(self, metro: str, path: str, endpoint: str) -> dict:
        url = API_URL_TEMPLATE.format(metro=metro) + path
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + self._token(),
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        code = "error"
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                code = str(resp.status)
                body = resp.read()
            return json.loads(body)
        except urllib.error.HTTPError as exc:
            code = str(exc.code)
            exc.close()
            raise ApiError(code) from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # Only the exception class is reported, never its message or the request.
            raise ApiError(f"{code}:{type(exc).__name__}") from None
        finally:
            METRICS.inc("ukc_bridge_api_requests_total", {"metro": metro, "endpoint": endpoint, "code": code})


def first_instance(doc: dict) -> dict:
    items = ((doc or {}).get("data") or {}).get("instances") or [{}]
    return items[0] or {}


# --------------------------------------------------------------------------- Loki push
class LokiPusher:
    def __init__(self, url: str) -> None:
        self.url = url
        self.lock = threading.Lock()
        self.pending: list[tuple[dict, str, str, dict | None]] = []
        self.structured_metadata = True
        self._last_ns = 0
        METRICS.set("ukc_bridge_structured_metadata_enabled", {}, 1)

    def _now_ns(self) -> int:
        # Strictly increasing timestamps keep the order of lines inside a stream.
        t = time.time_ns()
        if t <= self._last_ns:
            t = self._last_ns + 1
        self._last_ns = t
        return t

    def add(self, labels: dict, line: str, metadata: dict | None = None) -> None:
        with self.lock:
            self.pending.append((labels, str(self._now_ns()), line, metadata))
            overflow = len(self.pending) - MAX_PENDING_LINES
            if overflow > 0:
                del self.pending[:overflow]
                METRICS.inc("ukc_bridge_loki_lines_dropped_total", {"reason": "buffer_full"}, overflow)

    def _encode(self, batch: list) -> bytes:
        streams: dict[tuple, dict] = {}
        for labels, ts, line, meta in batch:
            lab = dict(labels)
            if meta and not self.structured_metadata:
                lab.update(meta)
            key = tuple(sorted(lab.items()))
            stream = streams.setdefault(key, {"stream": lab, "values": []})
            if meta and self.structured_metadata:
                stream["values"].append([ts, line, meta])
            else:
                stream["values"].append([ts, line])
        return json.dumps({"streams": list(streams.values())}).encode("utf-8")

    def _post(self, body: bytes) -> int:
        req = urllib.request.Request(self.url, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        })
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code
        except (urllib.error.URLError, OSError):
            return 0

    def flush(self) -> bool:
        with self.lock:
            batch, self.pending = self.pending, []
        if not batch:
            return True
        code = self._post(self._encode(batch))
        if code == 400 and self.structured_metadata and any(item[3] for item in batch):
            self.structured_metadata = False
            METRICS.set("ukc_bridge_structured_metadata_enabled", {}, 0)
            log("warn", "push with structured metadata rejected, sending instance_uuid as a label from now on", code=code)
            code = self._post(self._encode(batch))
        if 200 <= code < 300:
            per_metro: dict[str, int] = {}
            for labels, _, _, _ in batch:
                if labels.get("source") == "unikraft-console":
                    per_metro[labels.get("metro", "")] = per_metro.get(labels.get("metro", ""), 0) + 1
            for metro, n in per_metro.items():
                METRICS.inc("ukc_bridge_log_lines_total", {"metro": metro}, n)
            return True
        METRICS.inc("ukc_bridge_loki_push_failures_total", {"code": str(code)})
        if 400 <= code < 500 and code != 429:
            # The payload itself is rejected: retrying the same lines cannot succeed.
            METRICS.inc("ukc_bridge_loki_lines_dropped_total", {"reason": f"rejected_{code}"}, len(batch))
            log("warn", "loki push rejected, lines dropped", code=code, lines=len(batch))
            return False
        with self.lock:
            self.pending = (batch + self.pending)[-MAX_PENDING_LINES:]
        log("warn", "loki push failed, will retry", code=code, lines=len(batch))
        return False


PUSHER = LokiPusher(LOKI_PUSH_URL)


# --------------------------------------------------------------------------- console log tailing
class LogTail:
    __slots__ = ("pos", "rem")

    def __init__(self) -> None:
        self.pos: int | None = None   # absolute byte offset of the next unread byte
        self.rem = b""                # unterminated tail of the last chunk


def load_cursors() -> dict[str, LogTail]:
    """Read positions saved by a previous run; an instance not listed starts fresh."""
    try:
        with open(CURSOR_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh).get("cursors") or {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as exc:
        log("warn", "cursor file unreadable, starting fresh", error=type(exc).__name__)
        return {}
    tails: dict[str, LogTail] = {}
    for uuid, item in saved.items():
        try:
            tail = LogTail()
            tail.pos = int(item["pos"])
            tail.rem = base64.b64decode(item.get("rem") or "")
            tails[uuid] = tail
        except (KeyError, TypeError, ValueError):
            continue
    log("info", "resuming console logs from saved cursors", instances=len(tails))
    return tails


class CursorStore:
    def __init__(self) -> None:
        self.last_saved: dict[str, tuple] = {}
        self.disabled = False

    def save(self, tails: dict[str, LogTail]) -> None:
        if self.disabled:
            return
        snapshot = {u: (t.pos, t.rem) for u, t in tails.items() if t.pos is not None}
        if snapshot == self.last_saved:
            return
        doc = {"version": 1, "saved_at": time.time(),
               "cursors": {u: {"pos": pos, "rem": base64.b64encode(rem).decode("ascii")} for u, (pos, rem) in snapshot.items()}}
        tmp = CURSOR_FILE + ".tmp"
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            os.replace(tmp, CURSOR_FILE)
            self.last_saved = snapshot
        except OSError as exc:
            self.disabled = True
            log("warn", "cannot save cursors, a restart will re-read recent console history", error=type(exc).__name__, state_dir=STATE_DIR)


CURSORS = CursorStore()


def read_new_lines(api: UkcApi, metro: str, inst: dict, tail: LogTail) -> list[str]:
    uuid = inst["uuid"]
    name = inst.get("name") or uuid
    path = f"/v1/instances/{uuid}/log"
    if tail.pos is None:
        rec = first_instance(api.get(metro, f"{path}?offset=-1&limit=1", "log"))
        avail = rec.get("available") or {}
        start, end = int(avail.get("start", 0)), int(avail.get("end", 0))
        tail.pos = max(start, end - LOG_INITIAL_BACKLOG)
        tail.rem = b""
        log("info", "tailing console log", metro=metro, instance=name, from_offset=tail.pos, log_end=end)

    lines: list[str] = []
    for _ in range(LOG_MAX_CHUNKS_PER_CYCLE):
        # Read from one byte before the cursor. The API answers an offset equal to
        # the end of the log with an empty range and available={0,0}, which looks
        # like a reset log; with one byte of overlap every answer carries the real
        # "available" window.
        req_off = tail.pos - 1 if tail.pos > 0 else 0
        try:
            rec = first_instance(api.get(metro, f"{path}?offset={req_off}&limit={LOG_CHUNK_BYTES}", "log"))
        except ApiError:
            if lines:
                return lines   # keep what was read; the cursor matches these lines
            raise
        rng = rec.get("range") or {}
        avail = rec.get("available") or {}
        r_start, r_end = int(rng.get("start", 0)), int(rng.get("end", 0))
        a_start, a_end = int(avail.get("start", 0)), int(avail.get("end", 0))
        data = base64.b64decode(rec.get("output") or "")

        if a_end < tail.pos or (tail.pos > 0 and r_end == 0 and a_end == 0):
            METRICS.inc("ukc_bridge_log_resets_total", {"metro": metro})
            log("warn", "console log is shorter than the cursor, starting over", metro=metro, instance=name, cursor=tail.pos, log_end=a_end)
            tail.pos, tail.rem = a_start, b""
            continue
        if r_start > req_off:
            skipped = r_start - tail.pos
            if skipped > 0:
                METRICS.inc("ukc_bridge_log_bytes_skipped_total", {"metro": metro}, skipped)
                tail.rem = b""
        elif tail.pos > 0 and r_start == req_off:
            data = data[1:]

        tail.pos = max(tail.pos, r_end)
        parts = (tail.rem + data).split(b"\n")
        tail.rem = parts.pop()
        for raw in parts:
            text = raw.rstrip(b"\r").decode("utf-8", "replace")
            if text.strip():
                lines.append(text)
        if len(tail.rem) > MAX_LINE_BYTES:
            lines.append(tail.rem.decode("utf-8", "replace"))
            tail.rem = b""
        if r_end >= a_end or not data:
            break
    return lines


# --------------------------------------------------------------------------- poll loop
class State:
    last_loop = time.time()


def poll_once(api: UkcApi, tails: dict[str, LogTail]) -> None:
    started = time.monotonic()
    all_ok = True
    seen: set[str] = set()
    for metro in METROS:
        try:
            doc = api.get(metro, "/v1/instances", "instances")
            instances = ((doc or {}).get("data") or {}).get("instances") or []
        except ApiError as exc:
            all_ok = False
            log("warn", "instance list failed", metro=metro, code=exc.code)
            continue
        METRICS.set_inventory(metro, instances)
        METRICS.set("ukc_bridge_metro_last_success_timestamp_seconds", {"metro": metro}, time.time())
        for inst in instances:
            uuid = inst.get("uuid")
            if not uuid:
                continue
            seen.add(uuid)
            tail = tails.setdefault(uuid, LogTail())
            try:
                lines = read_new_lines(api, metro, inst, tail)
            except ApiError as exc:
                log("warn", "console log read failed", metro=metro, instance=inst.get("name") or uuid, code=exc.code)
                if exc.code == "400":
                    tail.pos = None   # re-anchor on the next cycle
                continue
            labels = {"source": "unikraft-console", "metro": metro, "instance_name": inst.get("name") or uuid}
            for line in lines:
                PUSHER.add(labels, line, {"instance_uuid": uuid})
    if all_ok:
        for uuid in list(tails):
            if uuid not in seen:
                del tails[uuid]   # instance deleted
    if PUSHER.flush() and not PUSHER.pending:
        CURSORS.save(tails)   # only positions whose lines reached Loki
    if all_ok:
        METRICS.set("ukc_bridge_last_success_timestamp_seconds", {}, time.time())
    METRICS.set("ukc_bridge_poll_duration_seconds", {}, time.monotonic() - started)


# --------------------------------------------------------------------------- alert webhooks
ROUTES = {"/alerts/page": "page", "/alerts/ticket": "ticket", "/alerts/heartbeat": "heartbeat"}


def handle_alerts(route: str, payload: dict) -> int:
    receiver = payload.get("receiver", "")
    group_status = payload.get("status", "")
    count = 0
    for alert in payload.get("alerts") or []:
        status = alert.get("status") or group_status or "unknown"
        labels = alert.get("labels") or {}
        annotations = alert.get("annotations") or {}
        fields: list[tuple[str, object]] = [
            ("ts", _ts()), ("level", "info"), ("msg", "alert notification"),
            ("route", route), ("receiver", receiver), ("status", status),
            ("alertname", labels.get("alertname", "")), ("severity", labels.get("severity", "")),
        ]
        fields.extend((k, labels[k]) for k in sorted(labels) if k not in ("alertname", "severity"))
        fields.extend([
            ("summary", annotations.get("summary", "")),
            ("starts_at", alert.get("startsAt", "")),
            ("ends_at", alert.get("endsAt", "")),
            ("fingerprint", alert.get("fingerprint", "")),
        ])
        line = " ".join(f"{k}={_q(v)}" for k, v in fields)
        print(line, flush=True)
        PUSHER.add({"source": "alertmanager", "route": route, "status": status}, line)
        METRICS.inc("ukc_bridge_alert_notifications_total", {"route": route, "status": status})
        count += 1
    PUSHER.flush()
    return count


# --------------------------------------------------------------------------- HTTP server
class Handler(BaseHTTPRequestHandler):
    server_version = "ukc-bridge/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:   # no per-request access log
        return

    def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/metrics":
            self._send(200, METRICS.render().encode("utf-8"), "text/plain; version=0.0.4; charset=utf-8")
        elif path in ("/healthz", "/-/healthy", "/-/ready"):
            healthy = time.time() - State.last_loop < max(120.0, 4 * POLL_INTERVAL)
            self._send(200 if healthy else 503, b"ok\n" if healthy else b"poll loop stalled\n")
        else:
            self._send(404, b"not found\n")

    def do_POST(self) -> None:  # noqa: N802
        route = ROUTES.get(self.path.split("?", 1)[0])
        if route is None:
            self._send(404, b"not found\n")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_WEBHOOK_BYTES:
            self._send(413 if length > MAX_WEBHOOK_BYTES else 400, b"bad request body\n")
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            self._send(400, b"invalid json\n")
            return
        if not isinstance(payload, dict):
            self._send(400, b"invalid payload\n")
            return
        handle_alerts(route, payload)
        self._send(200, b"ok\n")


def main() -> int:
    if not os.path.isfile(TOKEN_PATH):
        log("error", "token file not found", path=TOKEN_PATH)
        return 1
    for route in ROUTES.values():
        for status in ("firing", "resolved"):
            METRICS.inc("ukc_bridge_alert_notifications_total", {"route": route, "status": status}, 0)
    for metro in METROS:
        METRICS.inc("ukc_bridge_log_lines_total", {"metro": metro}, 0)
    # ukc_bridge_last_success_timestamp_seconds stays absent until the first full
    # poll succeeds; the UkcBridgeStale rule treats absence as stale.

    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()

    def _stop(signum: int, _frame: object) -> None:
        log("info", "stopping", signal=signum)
        STOP.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log("info", "ukc-bridge started", metros=",".join(METROS), poll_interval_s=POLL_INTERVAL, port=LISTEN_PORT, loki=LOKI_PUSH_URL)

    api = UkcApi(TOKEN_PATH)
    tails = load_cursors()
    while not STOP.is_set():
        t0 = time.monotonic()
        try:
            poll_once(api, tails)
        except Exception as exc:  # one bad cycle must not stop the bridge
            log("error", "poll cycle failed", error=type(exc).__name__)
        State.last_loop = time.time()
        STOP.wait(max(1.0, POLL_INTERVAL - (time.monotonic() - t0)))
    server.shutdown()
    PUSHER.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
