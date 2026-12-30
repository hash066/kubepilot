"""Each test is a way KubePilot could have been wrong in silence."""

import json
import threading
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

import kubepilot
from kubepilot import (
    actions, audit, cli, cluster, config, detectors, gitops, rca, remediator, state,
)
from kubepilot.loganalysis import scrub
from kubepilot.models import Incident, Plan
from kubepilot.policy import APPROVE, AUTO, RemediationPolicy
from kubepilot.skills import Skill, SkillRegistry
from test_safety import OOM, STABLE, _fake_cluster, _limits, _live, _pod

ROOT = Path(__file__).resolve().parents[1]
OWN = {"owner": ("ReplicaSet", "api-1a"), "labels": {"pod-template-hash": "1a"}}


def _oom_pod(**kw):
    return _pod("api-1a-x", containers=[_limits("app", "64Mi")], statuses=[OOM], **OWN, **kw)


def _deny(monkeypatch, *denied):
    """Make the API server refuse some listings."""
    real = cluster._kubectl_json

    def fake(args, namespace, context):
        if args[1].split(",")[0] in denied:
            raise cluster.ClusterError("forbidden")
        return real(args, namespace, context)
    monkeypatch.setattr(cluster, "_kubectl_json", fake)


def _plan(**kw):
    base = dict(skill="llm", action="x", summary="", root_cause="", risk="low", auto=False)
    return Plan(**{**base, **kw})


# ── not being able to look is not good news ───────────────────────────────────
def test_unreadable_listing_resolves_nothing(monkeypatch):
    monkeypatch.setattr(cluster, "current_context", lambda: "test")
    hpa = {"metadata": {"name": "web", "namespace": "shop"}, "spec": {"maxReplicas": 0}}
    _fake_cluster(monkeypatch, hpa=[hpa])
    cli.main(["scan"])
    _fake_cluster(monkeypatch)
    _deny(monkeypatch, "hpa")
    cli.main(["scan"])
    assert [i["status"] for i in state.all_incidents()] == ["open"]
    _fake_cluster(monkeypatch)
    cli.main(["scan"])
    assert [i["status"] for i in state.all_incidents()] == ["resolved"]


def test_unknown_ownership_waits(monkeypatch):
    _fake_cluster(monkeypatch, pods=[_oom_pod()])
    [inc], _ = cluster.scan(False)
    assert RemediationPolicy().decision(rca.diagnose(inc, SkillRegistry.load())) == AUTO
    _deny(monkeypatch, "deployments")
    [inc], _ = cluster.scan(False)
    verdict, why = RemediationPolicy().evaluate(rca.diagnose(inc, SkillRegistry.load()))
    assert verdict == APPROVE and "could not be read" in why


def test_cpu_metrics_alone_do_not_size_memory():
    inc = Incident(namespace="s", kind="Pod", name="p", workload="p", reason="MissingLimits",
                   severity="low", owner_kind="Deployment", container="c",
                   usage={"cpu_m": 5, "memory_bytes": 0})
    assert RemediationPolicy().decision(rca.diagnose(inc, SkillRegistry.load())) == APPROVE


@pytest.mark.parametrize("make", [
    lambda p: p.symlink_to(p.parent / "gone.toml"), lambda p: p.mkdir(),
    lambda p: p.write_text("auto_max_risk = []"), lambda p: p.write_bytes(b"\xff\xfe")])
def test_a_broken_policy_file_switches_automation_off(make):
    make(config.home_dir() / "policy.toml")
    assert RemediationPolicy.load().require_approval_all


def test_system_namespaces_cannot_be_unprotected():
    (config.home_dir() / "policy.toml").write_text('protected_namespaces = ["payments"]')
    assert {"payments", "kube-system", "kubepilot-system"} <= set(
        RemediationPolicy.load().protected_namespaces)


@pytest.mark.parametrize("verb,params", [
    ("set_resources", {"container": "a", "requests": ["memory=8Gi"]}),
    ("patch", {"patch": {"spec": {"template": {"spec": {"containers": [
        {"name": "a", "resources": {"limits": {"memory": "8Gi"}}}]}}}}})])
def test_memory_ceiling_covers_requests_and_patches(verb, params):
    plan = _plan(auto=True, action_spec={"verb": verb, "target": "Deployment", "workload": "a",
                                         "namespace": "s", "params": params})
    verdict, why = RemediationPolicy().evaluate(plan)
    assert verdict == APPROVE and "ceiling" in why


# ── applying ──────────────────────────────────────────────────────────────────
RESTART = "kubectl -n shop rollout restart deployment/api"


def test_a_plan_without_a_check_gets_one(monkeypatch):
    ran = _live(monkeypatch, results={"rollout": (True, "ok")})
    result = remediator.apply(_plan(commands=[RESTART]), sim=False, dry_run=False)
    assert result.outcome == remediator.APPLIED
    assert ran[-1][3:6] == ["rollout", "status", "deployment/api"]


def test_approved_command_strings_pass_the_reconcile_guard(monkeypatch):
    ran = _live(monkeypatch, live={**STABLE, "metadata": {"generation": 2}})
    result = remediator.apply(_plan(commands=[RESTART]), sim=False, dry_run=False)
    assert result.outcome == remediator.DEFERRED and ran == []


def test_undo_names_the_revision_that_was_live(monkeypatch):
    live = {**STABLE, "metadata": {"generation": 1, "annotations": {cluster.REVISION: "4"}}}
    _live(monkeypatch, live=live)
    result = remediator.apply(_plan(commands=[RESTART]), sim=False, dry_run=False)
    assert result.undo == ["kubectl -n shop rollout undo deployment/api --to-revision=4"]
    assert actions.safe_kubectl_argv(result.undo[0])


def test_without_a_known_revision_there_is_no_blind_undo(monkeypatch):
    _live(monkeypatch)
    result = remediator.apply(_plan(commands=[RESTART]), sim=False, dry_run=False)
    assert result.outcome == remediator.APPLIED and result.changed and result.undo == []


def test_only_steps_that_ran_can_be_undone(monkeypatch):
    live = {**STABLE, "metadata": {"generation": 1, "annotations": {cluster.REVISION: "4"}}}
    _live(monkeypatch, live=live)
    monkeypatch.setattr(cluster, "run_kubectl",
                        lambda argv, **kw: ("deployment/web" not in argv, ""))
    plan = _plan(commands=[RESTART, RESTART.replace("api", "web")])
    result = remediator.apply(plan, sim=False, dry_run=False)
    assert result.outcome == remediator.FAILED
    assert result.undo == ["kubectl -n shop rollout undo deployment/api --to-revision=4"]


def test_a_fault_that_comes_back_forgets_the_old_undo():
    inc = Incident(namespace="shop", name="api-1", reason="OOMKilled", kind="Pod",
                   workload="api", severity="high")
    state.sync([inc], namespace=None, live=True)
    state.set_status(inc.id, "resolved", undo=["kubectl -n shop rollout undo deployment/api"])
    state.sync([inc], namespace=None, live=True)
    assert state.get(inc.id)["status"] == "open" and "undo" not in state.get(inc.id)


@pytest.mark.parametrize("owner,planned", [("StatefulSet", "db"), ("Deployment", None)])
def test_an_explicit_kind_means_the_owner_not_the_pod(owner, planned):
    skill = Skill(name="s", title="s", reasons=["HighRestarts"], verb="rollout_restart",
                  target="StatefulSet", severity="low", risk="low", auto=True, summary="s",
                  action="restart")
    inc = Incident(namespace="shop", name="db-0", reason="HighRestarts", kind="Pod",
                   severity="low", owner_kind=owner, workload="db")
    spec = rca.plan_from_skill(inc, skill).action_spec
    assert (spec and spec["workload"]) == planned


def test_rolling_back_to_a_broken_state_counts_once(monkeypatch, capsys):
    monkeypatch.setattr(cluster, "current_context", lambda: "test")
    _fake_cluster(monkeypatch, pods=[_oom_pod()])
    live = {**STABLE, "metadata": {"generation": 1, "annotations": {cluster.REVISION: "4"}}}
    _live(monkeypatch, live=live)
    cli.main(["run"])
    [rec] = state.all_incidents()
    monkeypatch.setattr(cluster, "run_kubectl",
                        lambda argv, **kw: ("status" not in argv, "back to out of memory"))
    assert cli.main(["rollback", rec["id"], "--yes"]) == 0
    assert "not healthy in that state" in capsys.readouterr().out
    assert cli.main(["rollback", rec["id"], "--yes"]) == 1


@pytest.mark.parametrize("spec,outcome", [
    ({"minReplicas": 5}, remediator.FAILED), ({"maxReplicas": 3}, remediator.SATISFIED),
    ({"maxReplicas": 9}, remediator.APPLIED)])
def test_hpa_patch_has_to_fit_the_live_bounds(monkeypatch, spec, outcome):
    _live(monkeypatch, live={"spec": {"minReplicas": 1, "maxReplicas": 3}})
    plan = _plan(action_spec={"verb": "patch", "target": "HorizontalPodAutoscaler",
                              "workload": "web", "namespace": "shop",
                              "params": {"patch": {"spec": spec}}})
    assert remediator.apply(plan, sim=False, dry_run=False).outcome == outcome


def test_an_attempt_is_reserved_atomically():
    got = []
    threads = [threading.Thread(target=lambda: got.append(state.reserve_attempt("k", 3)))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    mine = [a for a in got if a]
    assert len(mine) == 3
    state.release_attempt("k", mine[0])
    assert state.recent_attempts("k") == 2 and mine[0] not in state._load_attempts()["k"]


def test_dry_run_leaves_no_trace(monkeypatch, capsys):
    monkeypatch.setattr(cluster, "current_context", lambda: "test")
    monkeypatch.setenv("KUBEPILOT_GIT_REPO", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(gitops, "open_pr", lambda *a, **k: pytest.fail("opened a pull request"))
    privileged = {"name": "app", "securityContext": {"privileged": True}, **_limits("app", "1Gi")}
    _fake_cluster(monkeypatch, pods=[_oom_pod(), _pod("web-1a-x", containers=[privileged], owner=(
        "ReplicaSet", "web-1a"), labels={"pod-template-hash": "1a"})])
    ran = _live(monkeypatch)
    assert cli.main(["run", "--dry-run", "--pr"]) == 0
    assert "would open PR" in capsys.readouterr().out
    assert cli.main(["fix", "--dry-run"]) == 0
    assert ran == [] and not list(config.home_dir().rglob("*.json*"))


# ── identity and isolation ────────────────────────────────────────────────────
def test_two_containers_are_two_incidents(monkeypatch):
    pod = _pod("api-1a-x", containers=[_limits("app", "64Mi"), _limits("side", "64Mi")],
               statuses=[OOM, {**OOM, "name": "side"}], **OWN)
    _fake_cluster(monkeypatch, pods=[pod])
    incidents, _ = cluster.scan(False)
    assert [i.container for i in incidents] == ["app", "side"]
    assert len({i.id for i in incidents}) == 2


def test_lookalike_contexts_do_not_share_state():
    dirs = set()
    for name, simulated in (("a/b", False), ("a:b", False), ("a_b", False), ("sim", False),
                            ("sim", True), ("", False), ("default", False)):
        config.set_scope(name, simulated=simulated)
        dirs.add(config.scope_dir())
    assert len(dirs) == 7


def test_a_slow_writer_keeps_its_lock(tmp_path):
    order = []

    def second():
        with config.locked(tmp_path / "f"):
            order.append("second")
    with config.locked(tmp_path / "f"):
        thread = threading.Thread(target=second)
        thread.start()
        time.sleep(0.1)
        order.append("first")
    thread.join()
    assert order == ["first", "second"]


def test_infinite_number_in_config_is_not_a_crash(capsys):
    (config.home_dir() / "config.toml").write_text("metrics_port = inf")
    assert config.Config.load().metrics_port == 0


def test_the_model_is_asked_once_per_open_incident(monkeypatch):
    monkeypatch.setattr(cluster, "current_context", lambda: "test")
    monkeypatch.setenv("KUBEPILOT_API_URL", "https://cp")
    calls = []

    def llm(inc, *a):
        calls.append(inc.id)
        return _plan(source="llm", root_cause="because", remote_incident_id="r1",
                     commands=[RESTART])
    monkeypatch.setattr(rca, "_llm_plan", llm)
    crash = {"name": "app", "restartCount": 3, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}
    pod = _pod("api-1a-x", containers=[_limits("app", "1Gi")], statuses=[crash], **OWN)
    _fake_cluster(monkeypatch, pods=[pod])
    _live(monkeypatch)
    for _ in range(3):
        cli.main(["run"])
    [rec] = state.all_incidents()
    assert len(calls) == 1
    assert rec["plan"]["root_cause"] == "because" and rec["plan"]["remote_incident_id"] == "r1"


# ── audit ─────────────────────────────────────────────────────────────────────
def test_audit_verify_reports_every_kind_of_damage():
    audit.record("x", big="y" * 200_000)  # longer than one read of the tail
    audit.record("x")
    assert audit.verify() == (2, None)
    path = audit.path()
    good = path.read_bytes()
    path.write_bytes(good.splitlines(True)[0] + b"\xff\xfe\n")
    assert audit.verify() == (2, 2)
    stripped = [json.loads(line) for line in good.splitlines()]
    path.write_text("".join(json.dumps({k: v for k, v in e.items() if k != "prev"}) + "\n"
                            for e in stripped))
    assert audit.verify() == (2, 1)
    path.write_bytes(good + b'{"cut')  # killed mid-write
    audit.record("after")
    assert audit.verify() == (4, 3) and audit.tail(1)[0]["event"] == "after"


# ── scrubbing ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_cut_off_secret_is_still_removed(quote):
    line = f"DB_PASSWORD={quote}correct horse " + "battery staple " * 1000
    out = scrub.scrub_line(line)
    assert "horse" not in out and "staple" not in out


def test_scrubbed_lines_respect_the_cap_and_stay_fast():
    start = time.monotonic()
    for line in ("a" * 10**6, "password" * 10**5, "a@" * 10**5, "1:" * 10**5, "x-secret=" * 10**5,
                 "10.1.2.3 " * 10**4):
        assert len(scrub.scrub_line(line)) <= scrub.MAX_LINE_CHARS
    assert time.monotonic() - start < 5
    assert scrub.prepare_logs("ERROR x\nERROR y", max_lines=0) == []


def test_router_sees_a_key_that_spans_lines(monkeypatch):
    from kubepilot.loganalysis.router import LogRCARouter
    seen = []
    router = LogRCARouter()
    monkeypatch.setattr(router, "_provider", lambda: SimpleNamespace(
        analyze=lambda logs, inc: seen.append((logs, inc))))
    router.analyze(["ERROR", "-----BEGIN RSA PRIVATE KEY-----", "MIIabc", "-----END RSA PRIVATE KEY-----"],
                   {"message": "token=abc123"})
    assert "MIIabc" not in str(seen) and "abc123" not in str(seen)


def test_model_text_is_clean_before_it_is_printed():
    from kubepilot.loganalysis.schema import LogDiagnosis
    assert LogDiagnosis(reason="a\x1b[2Jb", confidence=1, culprit_process="p").reason == "a[2Jb"
    with pytest.raises(ValueError):
        LogDiagnosis(reason="\x1b\x07", confidence=1, culprit_process="p")


# ── detectors ─────────────────────────────────────────────────────────────────
def test_root_is_reported_without_a_pointless_patch(monkeypatch):
    app = {"name": "app", "securityContext": {"runAsUser": 0}, **_limits("app", "1Gi")}
    _fake_cluster(monkeypatch, pods=[_pod("api-1a-x", containers=[app], **OWN)])
    [inc], _ = cluster.scan(False)
    assert inc.reason == "PrivilegedPod" and "root" in inc.message
    assert rca.diagnose(inc, SkillRegistry.load()).action_spec is None


@pytest.mark.parametrize("extra,probe,found", [
    ({}, {}, ["ProbeFailure"]), ({"started": False}, {}, []),
    ({}, {"initialDelaySeconds": 10**9}, []),
    ({"restartCount": 9, "lastState": {"terminated": {"finishedAt": "2020-01-01T00:00:00Z"}}}, {},
     ["ProbeFailure"])])  # old restarts do not hide it
def test_probe_failure_waits_for_the_probe(extra, probe, found):
    pod = _pod("p", containers=[{"readinessProbe": {"httpGet": {}, **probe}, **_limits("app", "1Gi")}],
               statuses=[{"name": "app", "ready": False, **extra,
                          "state": {"running": {"startedAt": "2020-01-01T00:00:00Z"}}}])
    assert [i["reason"] for i in detectors.scan_pod(pod)] == found


# ── GitOps and releases ───────────────────────────────────────────────────────
def test_an_open_pull_request_is_reused(monkeypatch):
    calls = []

    def request(method, url, token, **kw):
        calls.append((method, url))
        return [{"html_url": "https://github.com/o/r/pull/3"}]
    monkeypatch.setattr(gitops, "_request", request)
    url = gitops.open_pr("o/r", "release/1", "kubepilot/x", {"p": "t"}, "t", "b", "tok")
    assert url.endswith("/pull/3") and len(calls) == 1
    assert "head=o%3Akubepilot/x&base=release%2F1" in calls[0][1]


def test_one_version_everywhere():
    version = kubepilot.__version__
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == version
    for name in ("README.md", "deploy/README.md", "deploy/deployment.yaml", "deploy/smoke-test.sh"):
        text = (ROOT / name).read_text(encoding="utf-8")
        tags = {part.split()[0].strip('"') for part in text.split("hash066/kubepilot:")[1:]}
        assert tags == {f"v{version}"}, name
