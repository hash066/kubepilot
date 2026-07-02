"""Prometheus metrics — drop KubePilot into your existing observability.

Rather than being *another* dashboard, the operator exposes a ``/metrics`` endpoint your
Prometheus already scrapes and your Grafana already graphs. This is the integration-first
posture: KubePilot's state shows up where your team already looks.

**Stdlib only.** The Prometheus text exposition format is simple, so we format it by hand and
serve it with :mod:`http.server` — no ``prometheus_client`` dependency, the zero-dep core is
unchanged. The registry is a no-op until :func:`start` runs (in the long-running ``loop``), so
one-shot / ``--sim`` invocations pay nothing.

Series (all optionally labelled ``cluster``):
  * gauges  — ``kubepilot_cluster_health_score``, ``kubepilot_pods_total`` / ``_healthy``,
    ``kubepilot_open_incidents``, ``kubepilot_monthly_cost_usd`` / ``_waste_usd``,
    ``kubepilot_security_findings``
  * counters — ``kubepilot_remediations_total{outcome}``, ``kubepilot_prs_opened_total``
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_LOCK = threading.Lock()
_COUNTERS: dict[tuple[str, tuple], float] = {}
_GAUGES: dict[tuple[str, tuple], float] = {}
_ENABLED = False
_server: ThreadingHTTPServer | None = None

# name -> (type, help). Drives HELP/TYPE lines and which store a name reads from.
_META: dict[str, tuple[str, str]] = {
    "kubepilot_cluster_health_score": ("gauge", "Cluster health score (0-100)."),
    "kubepilot_pods_total": ("gauge", "Pods scanned."),
    "kubepilot_pods_healthy": ("gauge", "Healthy pods."),
    "kubepilot_open_incidents": ("gauge", "Open (unresolved) incidents."),
    "kubepilot_monthly_cost_usd": ("gauge", "Estimated monthly cost (USD)."),
    "kubepilot_monthly_waste_usd": ("gauge", "Estimated monthly waste (USD)."),
    "kubepilot_security_findings": ("gauge", "Security findings."),
    "kubepilot_remediations_total": ("counter", "Remediations applied, by outcome."),
    "kubepilot_prs_opened_total": ("counter", "GitOps pull requests opened."),
}


def inc(name: str, value: float = 1.0, **labels: str) -> None:
    if not _ENABLED:
        return
    key = (name, tuple(sorted(labels.items())))
    with _LOCK:
        _COUNTERS[key] = _COUNTERS.get(key, 0.0) + value


def set_gauge(name: str, value: float, **labels: str) -> None:
    if not _ENABLED:
        return
    key = (name, tuple(sorted(labels.items())))
    with _LOCK:
        _GAUGES[key] = float(value)


def render() -> str:
    """The full Prometheus text exposition for the current registry."""
    with _LOCK:
        counters = dict(_COUNTERS)
        gauges = dict(_GAUGES)
    out: list[str] = []
    for name, (mtype, help_text) in _META.items():
        store = counters if mtype == "counter" else gauges
        series = [(labels, val) for (n, labels), val in store.items() if n == name]
        if not series:
            continue
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} {mtype}")
        for labels, val in series:
            lbl = ("{" + ",".join(f'{k}="{_escape(v)}"' for k, v in labels) + "}") if labels else ""
            out.append(f"{name}{lbl} {_fmt(val)}")
    return "\n".join(out) + "\n"


def start(port: int) -> bool:
    """Start the scrape server once, in a daemon thread. Returns True if serving."""
    global _server, _ENABLED
    if _server is not None:
        return True
    try:
        _server = ThreadingHTTPServer(("0.0.0.0", port), _Handler)  # noqa: S104 (operator opt-in)
    except OSError:
        return False
    _ENABLED = True
    threading.Thread(target=_server.serve_forever, daemon=True).start()
    return True


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        if self.path.rstrip("/") in ("/metrics", ""):
            body = render().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.rstrip("/") == "/healthz":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *_a) -> None:  # keep scrapes out of the loop's stdout
        return


def _escape(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt(val: float) -> str:
    return str(int(val)) if float(val).is_integer() else repr(val)
