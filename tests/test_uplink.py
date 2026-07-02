"""Fleet telemetry uplink — payload shapes, gating, and the --sim / off guards."""

from __future__ import annotations

import json
import urllib.error
from types import SimpleNamespace

from kubepilot import cli, uplink


class _CM:
    def __init__(self, body: bytes = b"{}"):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _capture(monkeypatch, response: dict | None = None) -> list[dict]:
    calls: list[dict] = []
    body = json.dumps(response or {}).encode()

    def fake_urlopen(req, timeout=10):
        # urllib stores header keys capitalized (X-tenant-id); HTTP is case-insensitive,
        # so normalise for assertions.
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        calls.append({
            "url": req.full_url,
            "method": req.method,
            "tenant": hdrs.get("x-tenant-id"),
            "auth": hdrs.get("authorization"),
            "body": json.loads(req.data.decode()),
        })
        return _CM(body)

    monkeypatch.setattr(uplink.urllib.request, "urlopen", fake_urlopen)
    return calls


def _client() -> uplink.UplinkClient:
    return uplink.UplinkClient("https://cp.example/", api_key="sk-1", tenant="acme",
                               cluster_id="prod-eu-1")


# ── snapshot ─────────────────────────────────────────────────────────────────────
def test_report_snapshot_shape(monkeypatch):
    calls = _capture(monkeypatch)
    snap = {"pods_total": 10, "pods_healthy": 8, "health_score": 80.0,
            "monthly_cost_usd": 1200.0, "monthly_waste_usd": 300.0, "security_findings": 2}
    assert _client().report_snapshot(snap, open_incidents=3) is True
    c = calls[0]
    assert c["url"] == "https://cp.example/v1/k8s/snapshot" and c["method"] == "POST"
    assert c["tenant"] == "acme" and c["auth"] == "Bearer sk-1"
    assert c["body"]["cluster"] == "prod-eu-1"
    assert c["body"]["pods_healthy"] == 8 and c["body"]["health_score"] == 80.0
    assert c["body"]["detail"]["open_incidents"] == 3


# ── incident ingest ──────────────────────────────────────────────────────────────
def test_report_incident_returns_upstream_id(monkeypatch):
    calls = _capture(monkeypatch, response={"incident_id": "cp-123", "created": True})
    inc = {"namespace": "shop", "kind": "Pod", "name": "cart-x", "reason": "OOMKilled",
           "severity": "high"}
    plan = {"summary": "raise mem", "root_cause": "oom", "confidence": 0.9,
            "action": "bump-memory-limit", "risk": "low"}
    rid = _client().report_incident(inc, plan)
    assert rid == "cp-123"
    body = calls[0]["body"]
    assert calls[0]["url"].endswith("/v1/k8s/incidents")
    assert body["cluster"] == "prod-eu-1" and body["reason"] == "OOMKilled"
    assert body["action"] == "bump-memory-limit"
    assert body["target"] == "shop/Pod/cart-x"


def test_report_incident_none_on_error(monkeypatch):
    def boom(_req, timeout=10):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(uplink.urllib.request, "urlopen", boom)
    assert _client().report_incident({"name": "x"}, {}) is None


# ── remediation ──────────────────────────────────────────────────────────────────
def test_report_remediation_maps_status(monkeypatch):
    calls = _capture(monkeypatch)
    assert _client().report_remediation("inc-9", action="set_resources",
                                        target="shop/Deployment/api", ok=True) is True
    body = calls[0]["body"]
    assert calls[0]["url"].endswith("/v1/k8s/remediate")
    assert body["incident_id"] == "inc-9" and body["status"] == "applied"
    calls.clear()
    _client().report_remediation("inc-9", action="scale", target="t", ok=False)
    assert calls[0]["body"]["status"] == "failed"


def test_report_remediation_requires_incident_id(monkeypatch):
    calls = _capture(monkeypatch)
    assert _client().report_remediation("", action="x", target="y", ok=True) is False
    assert calls == []  # no id → no network call at all


def test_uplink_degrades_on_error(monkeypatch):
    def boom(_req, timeout=10):
        raise urllib.error.URLError("control plane down")

    monkeypatch.setattr(uplink.urllib.request, "urlopen", boom)
    assert _client().report_snapshot({"pods_total": 1}) is False  # never raises


# ── from_config gating ───────────────────────────────────────────────────────────
def test_from_config_off_without_cluster_id():
    cfg = SimpleNamespace(api_url="https://cp", api_key="", tenant_id="t", cluster_id="",
                          uplink_enabled=lambda: False)
    assert uplink.from_config(cfg) is None


def test_from_config_builds_client_when_enabled():
    cfg = SimpleNamespace(api_url="https://cp", api_key="k", tenant_id="t",
                          cluster_id="c1", uplink_enabled=lambda: True)
    client = uplink.from_config(cfg)
    assert isinstance(client, uplink.UplinkClient) and client.cluster_id == "c1"


# ── the loop must never phone home in --sim, even when configured ────────────────
def test_sim_never_reports(monkeypatch):
    monkeypatch.setenv("KUBEPILOT_API_URL", "https://cp.example")
    monkeypatch.setenv("KUBEPILOT_CLUSTER_ID", "prod-eu-1")

    def boom(*_a, **_k):
        raise AssertionError("uplink fired during --sim!")

    monkeypatch.setattr(uplink.urllib.request, "urlopen", boom)
    assert cli.main(["--sim", "status"]) == 0        # sim → ctx.uplink is None → no call
    assert cli.main(["--sim", "run"]) == 0
