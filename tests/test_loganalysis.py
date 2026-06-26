import pytest

from kubepilot import rca
from kubepilot.loganalysis import scrub
from kubepilot.loganalysis.router import LogRCARouter, provider_name
from kubepilot.models import Incident, Plan


# ── scrub: de-noise, cap, redact ──────────────────────────────────────────────
def test_scrub_drops_info_and_debug():
    raw = "INFO starting up\nDEBUG connecting\nERROR boom: NPE at Foo.bar\n"
    lines = scrub.prepare_logs(raw)
    assert lines == ["ERROR boom: NPE at Foo.bar"]


def test_scrub_caps_line_count():
    raw = "\n".join(f"ERROR line {i}" for i in range(500))
    assert len(scrub.prepare_logs(raw, max_lines=50)) == 50


def test_scrub_redacts_secrets_and_ips():
    raw = ("ERROR auth failed password=hunter2 from 10.1.2.3\n"
           "ERROR token eyJhbGciOiJIUzI1.eyJzdWIiOiIx.SflKxwRJ\n"
           "ERROR Authorization: Bearer abc.def.ghi\n")
    out = "\n".join(scrub.prepare_logs(raw))
    assert "hunter2" not in out
    assert "10.1.2.3" not in out
    assert "eyJhbGciOiJIUzI1" not in out
    assert "<redacted" in out


# ── strict schema ─────────────────────────────────────────────────────────────
def test_log_diagnosis_valid_and_strict():
    from kubepilot.loganalysis.schema import LogDiagnosis
    d = LogDiagnosis(reason="DB pool exhausted", confidence=88, culprit_process="spring:HikariCP")
    assert d.confidence == 88
    with pytest.raises(Exception):  # extra field forbidden
        LogDiagnosis(reason="x", confidence=50, culprit_process="y", extra="nope")
    with pytest.raises(Exception):  # confidence out of range
        LogDiagnosis(reason="x", confidence=500, culprit_process="y")


# ── router selection (stdlib, no pydantic needed) ─────────────────────────────
def test_provider_name_default_is_remote(monkeypatch):
    monkeypatch.delenv("KUBEPILOT_LOG_PROVIDER", raising=False)
    monkeypatch.delenv("KUBEPILOT_OLLAMA_HOST", raising=False)
    assert provider_name() == "remote"


def test_provider_name_off_and_ollama(monkeypatch):
    monkeypatch.setenv("KUBEPILOT_LOG_PROVIDER", "off")
    assert provider_name() == "off"
    monkeypatch.setenv("KUBEPILOT_LOG_PROVIDER", "ollama")
    assert provider_name() == "ollama"


def test_router_analyze_degrades_to_none(monkeypatch):
    # A provider whose call fails must yield None, never raise — the loop survives.
    class Boom:
        def analyze(self, logs, inc):
            raise RuntimeError("endpoint down")
    r = LogRCARouter()
    monkeypatch.setattr(r, "_provider", lambda: Boom())
    assert r.analyze(["ERROR x"], {"reason": "CrashLoopBackOff"}) is None


def test_router_analyze_empty_logs_is_none():
    assert LogRCARouter().analyze([], {}) is None


# ── deterministic dominance ───────────────────────────────────────────────────
def _inc(reason):
    return Incident(namespace="shop", kind="Pod", name="api-x", workload="api",
                    reason=reason, severity="high")


def _plan(source="skill"):
    return Plan(skill="s", action="a", summary="", root_cause="", risk="medium",
                auto=False, source=source)


def test_should_analyze_only_opaque_or_fallback():
    assert rca.should_analyze_logs(_inc("CrashLoopBackOff"), _plan()) is True
    assert rca.should_analyze_logs(_inc("HighRestarts"), _plan()) is True
    assert rca.should_analyze_logs(_inc("OOMKilled"), _plan()) is False       # structured
    assert rca.should_analyze_logs(_inc("ImagePullBackOff"), _plan()) is False
    assert rca.should_analyze_logs(_inc("Whatever"), _plan("fallback")) is True


def test_enrich_is_noop_in_sim():
    inc, plan = _inc("CrashLoopBackOff"), _plan()
    out, notes = rca.enrich_with_logs(inc, plan, sim=True)
    assert notes == [] and out.log_diagnosis is None


def test_enrich_skips_structured_incident(monkeypatch):
    # OOMKilled is fully identified deterministically — the model must never be called.
    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        return "logs"
    monkeypatch.setattr("kubepilot.cluster.kubectl_logs", boom)
    out, notes = rca.enrich_with_logs(_inc("OOMKilled"), _plan(), sim=False)
    assert called["n"] == 0 and notes == [] and out.log_diagnosis is None
