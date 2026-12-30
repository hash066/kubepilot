from kubepilot.models import Plan
from kubepilot.policy import APPROVE, AUTO, RemediationPolicy

# A minimal, valid structured action — its mere presence is what makes a plan
# eligible for auto-apply under the new policy contract.
_SPEC = {"verb": "set_resources", "target": "Deployment", "workload": "api",
         "namespace": "shop", "params": {"container": "api", "limits": ["memory=192Mi"]}}


def _plan(risk, auto, *, structured=True, unsafe=False, commands=("kubectl get po",)):
    return Plan(skill="s", action="a", summary="", root_cause="", risk=risk,
                auto=auto, commands=list(commands),
                action_spec=_SPEC if structured else None, unsafe=unsafe)


def test_low_risk_structured_auto_applies():
    pol = RemediationPolicy()  # defaults: auto_remediate, auto_max_risk=low
    assert pol.decision(_plan("low", True)) == AUTO


def test_medium_and_high_require_approval_by_default():
    pol = RemediationPolicy()
    assert pol.decision(_plan("medium", False)) == APPROVE
    assert pol.decision(_plan("high", False)) == APPROVE
    # even a low-risk-classed plan that is not auto-eligible needs approval
    assert pol.decision(_plan("low", False)) == APPROVE


def test_raising_threshold_allows_medium():
    pol = RemediationPolicy(auto_max_risk="medium")
    assert pol.decision(_plan("medium", True)) == AUTO
    assert pol.decision(_plan("high", True)) == APPROVE


def test_kill_switch_blocks_everything():
    pol = RemediationPolicy(require_approval_all=True)
    assert pol.decision(_plan("low", True)) == APPROVE


def test_unstructured_plan_never_auto():
    # The cardinal rule: only the bounded compiler's structured output may auto-apply.
    # A legacy/manual/LLM plan (no action_spec) always routes to a human, even low+auto.
    pol = RemediationPolicy()
    assert pol.decision(_plan("low", True, structured=False)) == APPROVE


def test_unsafe_plan_never_auto():
    pol = RemediationPolicy()
    assert pol.decision(_plan("low", True, unsafe=True)) == APPROVE


def test_set_kv_validates():
    pol = RemediationPolicy()
    pol.set_kv("auto_max_risk", "high")
    assert pol.auto_max_risk == "high"
    pol.set_kv("auto_remediate", "false")
    assert pol.auto_remediate is False
    try:
        pol.set_kv("auto_max_risk", "bogus")
        assert False, "expected ValueError"
    except ValueError:
        pass
