"""The Prometheus exporter — real scrape over HTTP, text-format correctness."""

from __future__ import annotations

import socket
import urllib.request

from kubepilot import metrics


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _get(port: int, path: str) -> tuple[int, str]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
        return r.status, r.read().decode()


def test_exporter_serves_prometheus_text():
    # The server is a singleton (first start wins the port), so exercise everything here.
    port = _free_port()
    assert metrics.start(port) is True

    metrics.set_gauge("kubepilot_cluster_health_score", 92.5, cluster="prod-eu-1")
    metrics.set_gauge("kubepilot_open_incidents", 3, cluster="prod-eu-1")
    metrics.inc("kubepilot_remediations_total", outcome="applied", cluster="prod-eu-1")
    metrics.inc("kubepilot_remediations_total", outcome="applied", cluster="prod-eu-1")

    status, body = _get(port, "/metrics")
    assert status == 200
    assert "# TYPE kubepilot_cluster_health_score gauge" in body
    assert 'kubepilot_cluster_health_score{cluster="prod-eu-1"} 92.5' in body
    # integer gauge renders without a decimal point
    assert 'kubepilot_open_incidents{cluster="prod-eu-1"} 3' in body
    # counter accumulates; labels render in sorted-key order
    assert "# TYPE kubepilot_remediations_total counter" in body
    assert 'kubepilot_remediations_total{cluster="prod-eu-1",outcome="applied"} 2' in body

    assert _get(port, "/healthz") == (200, "ok")
