"""The hybrid write model: patch rendering, the GitHub PR flow, and loop routing."""

from __future__ import annotations

import json
import urllib.error
from types import SimpleNamespace

import pytest

from kubepilot import audit, cli, gitops, state

PATH_TMPL = "clusters/{namespace}/{workload}.patch.json"


def _spec(verb: str, target: str = "Deployment", **params: str) -> dict:
    return {"verb": verb, "target": target, "workload": "api",
            "namespace": "shop", "params": params}


# ── render_patch ────────────────────────────────────────────────────────────────
def test_render_scale():
    path, text = gitops.render_patch(_spec("scale", replicas="3"), PATH_TMPL)
    assert path == "clusters/shop/api.patch.json"
    doc = json.loads(text)
    assert doc["apiVersion"] == "apps/v1" and doc["kind"] == "Deployment"
    assert doc["metadata"] == {"name": "api", "namespace": "shop"}
    assert doc["spec"] == {"replicas": 3}


def test_render_patch_verb_keeps_identity_and_body():
    spec = _spec("patch", target="HorizontalPodAutoscaler",
                 patch=json.dumps({"spec": {"minReplicas": 1, "maxReplicas": 9}}))
    _, text = gitops.render_patch(spec, PATH_TMPL)
    doc = json.loads(text)
    assert doc["apiVersion"] == "autoscaling/v2" and doc["kind"] == "HorizontalPodAutoscaler"
    assert doc["spec"] == {"minReplicas": 1, "maxReplicas": 9}


def test_render_set_resources_requires_container():
    # A strategic merge keys containers by name; without one it cannot be expressed.
    assert gitops.render_patch(_spec("set_resources", limits="memory=256Mi"), PATH_TMPL) is None
    _, text = gitops.render_patch(
        _spec("set_resources", container="api", limits="memory=256Mi", requests="cpu=100m"),
        PATH_TMPL)
    c = json.loads(text)["spec"]["template"]["spec"]["containers"][0]
    assert c["name"] == "api"
    assert c["resources"] == {"limits": {"memory": "256Mi"}, "requests": {"cpu": "100m"}}


@pytest.mark.parametrize("verb", ["rollout_restart", "rollout_undo"])
def test_render_imperative_is_ineligible(verb):
    assert gitops.render_patch(_spec(verb), PATH_TMPL) is None


def test_render_unknown_target_is_none():
    assert gitops.render_patch(_spec("patch", target="Pod", patch="{}"), PATH_TMPL) is None


# ── open_pr (GitHub REST mocked at urllib) ───────────────────────────────────────
class _Resp:
    def __init__(self, payload: dict | list):
        self._b = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _mock_github(monkeypatch) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def fake_urlopen(req, timeout=20):
        calls.append((req.method, req.full_url))
        url = req.full_url
        if req.method == "GET" and "/pulls?" in url:
            return _Resp([])  # no pull request open for this branch yet
        if req.method == "GET" and "/git/ref/heads/" in url:
            return _Resp({"object": {"sha": "base123"}})
        if req.method == "POST" and url.endswith("/git/refs"):
            return _Resp({"ref": "refs/heads/kubepilot/x"})
        if req.method == "GET" and "/contents/" in url:
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)  # new file
        if req.method == "PUT" and "/contents/" in url:
            return _Resp({"content": {"path": "p"}})
        if req.method == "POST" and url.endswith("/pulls"):
            return _Resp({"html_url": "https://github.com/o/r/pull/7"})
        raise AssertionError(f"unexpected call {req.method} {url}")

    monkeypatch.setattr(gitops.urllib.request, "urlopen", fake_urlopen)
    return calls


def test_open_pr_issues_expected_sequence(monkeypatch):
    calls = _mock_github(monkeypatch)
    url = gitops.open_pr("o/r", "main", "kubepilot/x", {"clusters/a.json": "{}"},
                         "title", "body", "tok")
    assert url == "https://github.com/o/r/pull/7"
    # already open? → base sha → create branch → check file → put file → open PR
    assert [m for m, _ in calls] == ["GET", "GET", "POST", "GET", "PUT", "POST"]


def test_open_pr_degrades_to_none_on_error(monkeypatch):
    def boom(_req, timeout=20):
        raise urllib.error.URLError("no network")

    monkeypatch.setattr(gitops.urllib.request, "urlopen", boom)
    assert gitops.open_pr("o/r", "main", "b", {"p": "{}"}, "t", "bd", "tok") is None


# ── propose_fix ──────────────────────────────────────────────────────────────────
def _cfg(**kw) -> SimpleNamespace:
    base = dict(git_repo="o/r", git_base_branch="main",
                git_manifest_path=PATH_TMPL, github_token="tok")
    base.update(kw)
    return SimpleNamespace(**base)


def test_propose_fix_sim_never_touches_network(monkeypatch):
    monkeypatch.setattr(gitops.urllib.request, "urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("network in sim")))
    inc = {"id": "abc", "namespace": "shop", "name": "api-xyz"}
    plan = {"action_spec": _spec("scale", replicas="2"), "action": "scale"}
    outcome, detail = gitops.propose_fix(_cfg(), inc, plan, sim=True)
    assert outcome == gitops.SIM and "would open PR" in detail


def test_propose_fix_imperative_is_ineligible():
    plan = {"action_spec": _spec("rollout_undo"), "action": "undo"}
    outcome, _ = gitops.propose_fix(_cfg(), {"id": "a"}, plan, sim=False)
    assert outcome == gitops.INELIGIBLE


def test_propose_fix_without_action_spec_is_ineligible():
    outcome, _ = gitops.propose_fix(_cfg(), {"id": "a"}, {"action_spec": None}, sim=False)
    assert outcome == gitops.INELIGIBLE


def test_propose_fix_unconfigured_is_error():
    plan = {"action_spec": _spec("scale", replicas="2"), "action": "scale"}
    inc = {"id": "a", "namespace": "shop", "name": "api"}
    outcome, _ = gitops.propose_fix(_cfg(git_repo="", github_token=""), inc, plan, sim=False)
    assert outcome == gitops.ERROR


def test_propose_fix_live_opens_pr(monkeypatch):
    _mock_github(monkeypatch)
    inc = {"id": "abc", "namespace": "shop", "name": "api-xyz", "reason": "X"}
    plan = {"action_spec": _spec("scale", replicas="2"), "action": "scale", "risk": "medium"}
    outcome, detail = gitops.propose_fix(_cfg(), inc, plan, sim=False)
    assert outcome == gitops.OPENED and detail == "https://github.com/o/r/pull/7"


# ── loop routing (sim, offline) ─────────────────────────────────────────────────
def test_run_sim_pr_routes_by_risk():
    assert cli.main(["run", "--sim", "--pr"]) == 0
    recs = {r["reason"]: r["status"] for r in state.all_incidents()}
    # declarative high/medium fixes become PRs; low-risk structured auto-applies;
    # imperative/unstructured stay queued for a human.
    assert recs["PrivilegedPod"] == "pr_opened"
    assert recs["HPAMisconfigured"] == "pr_opened"
    assert recs["OOMKilled"] == "resolved"
    assert recs["CrashLoopBackOff"] == "awaiting_approval"
    assert "pull_request" in [e["event"] for e in audit.tail(50)]


def test_pr_opened_incidents_are_not_reopened():
    cli.main(["run", "--sim", "--pr"])
    cli.main(["run", "--sim", "--pr"])  # second pass must skip already-PR'd incidents
    prs = [e for e in audit.tail(100) if e["event"] == "pull_request"]
    assert len(prs) == 2  # privileged + hpa, exactly once each


def test_no_pr_flag_keeps_fixes_queued():
    assert cli.main(["run", "--sim", "--no-pr"]) == 0
    recs = {r["reason"]: r["status"] for r in state.all_incidents()}
    assert recs["PrivilegedPod"] == "awaiting_approval"
    assert recs["HPAMisconfigured"] == "awaiting_approval"
    assert "pull_request" not in [e["event"] for e in audit.tail(50)]
