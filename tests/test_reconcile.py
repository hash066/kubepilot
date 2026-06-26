from kubepilot import cluster, remediator

_SPEC = {"verb": "set_resources", "target": "Deployment", "workload": "api",
         "namespace": "shop", "params": {"limits": ["memory=192Mi"]}}


def _live(*, gen=5, obs=5, replicas=1, updated=1, mem="64Mi"):
    return {
        "metadata": {"generation": gen},
        "status": {"observedGeneration": obs, "replicas": replicas, "updatedReplicas": updated},
        "spec": {"template": {"spec": {"containers": [
            {"name": "c", "resources": {"limits": {"memory": mem}}}]}}},
    }


def test_mid_rollout_is_detected():
    assert remediator._mid_rollout(_live(gen=5, obs=4)) is True          # spec ahead of status
    assert remediator._mid_rollout(_live(replicas=3, updated=1)) is True  # not converged
    assert remediator._mid_rollout(_live()) is False                      # stable


def test_already_satisfied_exact_match():
    assert remediator._already_satisfied(_SPEC, _live(mem="192Mi")) is True
    assert remediator._already_satisfied(_SPEC, _live(mem="64Mi")) is False


def test_guard_skips_when_mid_rollout(monkeypatch):
    monkeypatch.setattr(cluster, "get_resource", lambda *a, **k: _live(gen=5, obs=4))
    outcome, note = remediator._reconcile_guard(_SPEC, None)
    assert outcome == remediator._SKIP and "mid-rollout" in note


def test_guard_satisfied_when_already_correct(monkeypatch):
    monkeypatch.setattr(cluster, "get_resource", lambda *a, **k: _live(mem="192Mi"))
    outcome, _ = remediator._reconcile_guard(_SPEC, None)
    assert outcome == remediator._SATISFIED


def test_guard_proceeds_when_stable_and_unsatisfied(monkeypatch):
    monkeypatch.setattr(cluster, "get_resource", lambda *a, **k: _live(mem="64Mi"))
    outcome, _ = remediator._reconcile_guard(_SPEC, None)
    assert outcome == remediator._PROCEED


def test_guard_proceeds_when_resource_unreadable(monkeypatch):
    # cannot confirm state → declarative apply is safe to retry
    monkeypatch.setattr(cluster, "get_resource", lambda *a, **k: None)
    assert remediator._reconcile_guard(_SPEC, None)[0] == remediator._PROCEED


def test_apply_refuses_unsafe_legacy_plan():
    from kubepilot.models import Plan
    bad = Plan(skill="x", action="a", summary="", root_cause="", risk="low", auto=False,
               commands=["kubectl delete deploy/api"])
    ok, log = remediator.apply(bad, sim=True, dry_run=False)
    assert ok is False
    assert any("refusing to execute" in line for line in log)
