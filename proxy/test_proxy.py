"""Proxy tests — run from the repo root: python -m pytest proxy/test_proxy.py

Not part of the CLI test suite (needs fastapi/httpx, which the stdlib core doesn't).
The outbound model call is monkeypatched, so no network / no key is required.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from proxy import app as appmod


def _reset() -> None:
    appmod._hits.clear()
    appmod._day.update(date="", count=0)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv("RATE_PER_MIN", "1000")
    monkeypatch.setenv("DAILY_CAP", "100000")
    _reset()
    return TestClient(appmod.app)


def test_diagnose_ok(client, monkeypatch):
    async def fake(user: str) -> str:
        assert "scrubbed" in user  # the prompt was built from the log lines
        return '```json\n{"reason":"db_pool_exhausted","confidence":88,' \
               '"culprit_process":"spring:HikariCP"}\n```'

    monkeypatch.setattr(appmod, "_call_model", fake)
    r = client.post("/v1/k8s/diagnose-logs",
                    json={"reason": "CrashLoopBackOff", "workload": "api",
                          "logs": ["ERROR HikariPool timeout", "INFO ignore me"]})
    assert r.status_code == 200
    assert r.json() == {"reason": "db_pool_exhausted", "confidence": 88,
                        "culprit_process": "spring:HikariCP"}


def test_server_side_scrub_defense_in_depth(client, monkeypatch):
    seen = {}

    async def fake(user: str) -> str:
        seen["user"] = user
        return '{"reason":"x","confidence":50,"culprit_process":"y"}'

    monkeypatch.setattr(appmod, "_call_model", fake)
    client.post("/v1/k8s/diagnose-logs",
                json={"logs": ["ERROR login password=hunter2 from 10.0.0.1"]})
    assert "hunter2" not in seen["user"] and "10.0.0.1" not in seen["user"]


def test_503_without_key(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    _reset()
    r = TestClient(appmod.app).post("/v1/k8s/diagnose-logs", json={"logs": ["ERROR x"]})
    assert r.status_code == 503


def test_422_when_nothing_survives_scrub(client, monkeypatch):
    monkeypatch.setattr(appmod, "_call_model",
                        lambda user: (_ for _ in ()).throw(AssertionError("should not call")))
    r = client.post("/v1/k8s/diagnose-logs", json={"logs": ["INFO nothing useful here"]})
    assert r.status_code == 422


def test_rate_limit(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk")
    monkeypatch.setenv("RATE_PER_MIN", "1")
    monkeypatch.setenv("DAILY_CAP", "100000")
    _reset()

    async def fake(user: str) -> str:
        return '{"reason":"x","confidence":50,"culprit_process":"y"}'

    monkeypatch.setattr(appmod, "_call_model", fake)
    c = TestClient(appmod.app)
    body = {"logs": ["ERROR boom"]}
    assert c.post("/v1/k8s/diagnose-logs", json=body).status_code == 200
    assert c.post("/v1/k8s/diagnose-logs", json=body).status_code == 429


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["configured"] is True
