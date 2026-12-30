"""The safety claims in README.md and SECURITY.md, each written as an attempt to break it."""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from kubepilot import actions, audit, cli, cluster, config, detectors, rca, remediator, state
from kubepilot.actions import Action, ActionError, UnsafeCommand
from kubepilot.loganalysis import scrub
from kubepilot.models import Incident, Plan
from kubepilot.policy import APPROVE, AUTO, RemediationPolicy
from kubepilot.skills import SkillRegistry


# ── five verbs, and approval does not unlock a sixth ──────────────────────────
@pytest.mark.parametrize("cmd", [
    # kubectl reads `get` as the password here and runs the delete
    "kubectl --password get delete pod x",
    "kubectl --client-key get delete pod x",
    "kubectl --kubeconfig /tmp/other get pods",
    "kubectl get pods --token abc",
    "kubectl get pods --as system:admin",
    "kubectl get --raw /api/v1/namespaces/shop/secrets",
    "kubectl get secret db -o yaml",
    "kubectl get secrets,configmaps -ojson",
    "kubectl get secret/db --output=jsonpath={.data}",
    "kubectl -n shop set image deployment/api api=evil:latest",
    "kubectl -n shop set env deployment/api A=b",
    "kubectl -n shop set serviceaccount deployment/api admin",
    "kubectl -n shop rollout pause deployment/api",
    "kubectl -n shop patch clusterrolebinding x -p '{\"subjects\":[]}'",
    "kubectl -n shop patch deployment/api --type=json -p '[{\"op\":\"remove\",\"path\":\"/spec\"}]'",
    "kubectl -n shop patch deployment/api --patch-file /tmp/x",
    "kubectl -n shop scale deployment/api --replicas=0",
    "kubectl -n shop scale deployment --all --replicas=1",
    "kubectl label ns shop a=b",
    "kubectl debug node/n1",
    "kubectl --context other get pods",
    "kubectl -n shop get pods --context=other",
    "kubectl rollout restart deployment/api",  # whichever namespace that is
    "kubectl -n shop scale deployment/api --replicas=" + "9" * 5000,
    "kubectl -n shop rollout undo deployment/api --to-revision=0",  # toggles
    "kubectl",
    "",
])
def test_command_string_is_refused(cmd):
    with pytest.raises(UnsafeCommand):
        actions.safe_kubectl_argv(cmd)


@pytest.mark.parametrize("cmd", [
    "kubectl -n shop get pods -o wide",
    "kubectl --namespace=shop describe secret db",  # shows sizes, not values
    "kubectl -n shop rollout status deployment/api --timeout=60s",
    "kubectl -n shop rollout undo deployment/api --to-revision=3",
    "kubectl -n shop set resources deployment/api -c api --limits=memory=1Gi",
    "kubectl scale deploy api -n shop --replicas=3",
])
def test_command_string_is_accepted(cmd):
    assert actions.safe_kubectl_argv(cmd)[0] == "kubectl"


def test_every_bundled_skill_passes_its_own_rules():
    for skill in SkillRegistry.load().skills:
        inc = Incident(namespace="shop", kind="Pod", name="api-1", workload="api",
                       reason=skill.reasons[0], severity="high", owner_kind="Deployment",
                       container="api", previous_revision=3, usage={"cpu_m": 5, "memory_bytes": 1},
                       spec_excerpt={"containers": [
                           {"name": "api", "resources": {"limits": {"memory": "1Gi"}}}]})
        plan = rca.plan_from_skill(inc, skill)
        assert plan.unsafe is False, skill.name
        assert bool(plan.action_spec) == skill.is_structured, (skill.name, plan.hold)
        for cmd in [*plan.verify, *plan.rollback]:
            actions.safe_kubectl_argv(cmd)
            assert not re.search(r"\{[a-z_]+\}", cmd), (skill.name, cmd)


# ── a patch can harden, it cannot do anything else ────────────────────────────
def _patch(container=None, **pod):
    spec = {"containers": [{"name": "api", **(container or {})}], **pod}
    return Action("patch", "Deployment", "api", "shop",
                  {"patch": {"spec": {"template": {"spec": spec}}}})


@pytest.mark.parametrize("action", [
    _patch({"image": "evil:latest"}),
    _patch({"command": ["sh"]}),
    _patch({"env": [{"name": "A", "value": "b"}]}),
    _patch({"$patch": "delete"}),
    _patch({"securityContext": {"privileged": True}}),
    _patch({"securityContext": {"privileged": 0}}),
    _patch({"securityContext": {"runAsUser": 0}}),
    _patch({"securityContext": {"capabilities": {"add": ["SYS_ADMIN"]}}}),
    _patch({"securityContext": {"capabilities": {"drop": ["NET_RAW"]}}}),  # replaces a longer list
    _patch({"livenessProbe": {"successThreshold": 2}}),
    _patch({"readinessProbe": {"periodSeconds": 0}}),
    _patch({"readinessProbe": {"exec": {"command": ["sh"]}}}),
    _patch({"resources": {"limits": {"memory": "512m"}}}),
    _patch({"resources": {"limits": None}}),
    _patch({"securityContext": {"privileged": False}}, hostNetwork=True),
    _patch({"securityContext": {"privileged": False}}, serviceAccountName="admin"),
    _patch({"securityContext": {"privileged": False}}, volumes=[]),
    _patch(),
    Action("patch", "Deployment", "api", "shop", {"patch": {"spec": None}}),
    Action("patch", "HorizontalPodAutoscaler", "api", "shop",
           {"patch": {"spec": {"scaleTargetRef": {"name": "x"}}}}),
    Action("patch", "HorizontalPodAutoscaler", "api", "shop",
           {"patch": {"spec": {"minReplicas": 9, "maxReplicas": 2}}}),
])
def test_patch_is_refused(action):
    with pytest.raises(ActionError):
        action.compile()


def test_hardening_patch_compiles():
    sc = {"privileged": False, "allowPrivilegeEscalation": False, "runAsNonRoot": True,
          "runAsUser": 1000, "capabilities": {"drop": ["ALL"]}}
    argv = _patch({"securityContext": sc}).compile()[0]
    assert json.loads(argv[-1])["spec"]["template"]["spec"]["containers"][0]["securityContext"] == sc


@pytest.mark.parametrize("kw", [{"workload": "api\n"}, {"namespace": "shop\n"},
                                {"params": {"limits": ["memory=1Gi"]}},
                                {"params": {"container": "a b", "limits": ["memory=1Gi"]}},
                                {"params": {"container": 123, "limits": ["memory=1Gi"]}},
                                {"params": {"container": "a", "limits": ["memory=" + "9" * 400]}}])
def test_names_are_matched_whole_and_the_container_is_required(kw):
    base = {"verb": "set_resources", "target": "Deployment", "workload": "api",
            "namespace": "shop", "params": {"container": "api", "limits": ["memory=1Gi"]}}
    Action(**base).compile()
    with pytest.raises(ActionError):
        Action(**{**base, **kw}).compile()


# ── the right workload, or none ───────────────────────────────────────────────
def _pod(name, *, owner=None, labels=None, containers=None, statuses=None, ns="shop", **meta):
    refs = [{"kind": owner[0], "name": owner[1], "controller": True}] if owner else []
    return {"metadata": {"name": name, "namespace": ns, "labels": labels or {},
                         "ownerReferences": refs, **meta},
            "spec": {"containers": containers or [{"name": "app"}]},
            "status": {"phase": "Running", "containerStatuses": statuses or []}}


@pytest.mark.parametrize("pod,expected", [
    (_pod("shop-db-0", owner=("StatefulSet", "shop-db")), ("StatefulSet", "shop-db")),
    (_pod("node-agent-x7k2p", owner=("DaemonSet", "node-agent")), ("DaemonSet", "node-agent")),
    (_pod("web-abc12-x", owner=("ReplicaSet", "web-abc12"), labels={"pod-template-hash": "abc12"}),
     ("Deployment", "web")),
    (_pod("web-abc12-x", owner=("ReplicaSet", "web-abc12")), ("ReplicaSet", "web-abc12")),
    (_pod("nightly-28-x", owner=("Job", "nightly-28")), ("Job", "nightly-28")),
    (_pod("bare-pod-1-2"), ("Pod", "bare-pod-1-2")),
])
def test_owner_comes_from_owner_references(pod, expected):
    assert detectors.pod_owner(pod) == expected


OOM = {"name": "app", "restartCount": 7, "state": {"waiting": {"reason": "CrashLoopBackOff"}},
       "lastState": {"terminated": {"reason": "OOMKilled"}}}


def _fake_cluster(monkeypatch, **lists):
    """Serve `kubectl get <resource>` from in-memory lists."""
    def fake(args, namespace, context):
        return {"items": lists.get(args[1].split(",")[0].split(".")[0]
                                   if args[1] != "pods.metrics.k8s.io" else "metrics", [])}
    monkeypatch.setattr(cluster, "_kubectl_json", fake)


def _limits(name, memory):
    return {"name": name, "resources": {"limits": {"memory": memory}} if memory else {}}


def test_statefulset_oom_is_fixed_on_the_statefulset(monkeypatch):
    _fake_cluster(monkeypatch, pods=[_pod("shop-db-0", owner=("StatefulSet", "shop-db"),
                                          containers=[_limits("app", "1Gi")], statuses=[OOM])])
    [inc], _ = cluster.scan(False)
    plan = rca.diagnose(inc, SkillRegistry.load())
    assert plan.commands == ["kubectl -n shop set resources statefulset/shop-db -c app "
                             "--limits=memory=1536Mi"]
    assert "statefulset/shop-db" in plan.verify[0] and "statefulset/shop-db" in plan.rollback[0]


def test_unowned_pod_gets_no_fix(monkeypatch):
    _fake_cluster(monkeypatch, pods=[_pod("bare", containers=[_limits("app", "1Gi")],
                                          statuses=[OOM])])
    [inc], _ = cluster.scan(False)
    plan = rca.diagnose(inc, SkillRegistry.load())
    assert plan.action_spec is None and RemediationPolicy().decision(plan) == APPROVE


def test_replicas_and_symptoms_fold_into_one_incident(monkeypatch):
    # An OOM-looping container also reports CrashLoopBackOff and a high restart count.
    own = {"owner": ("ReplicaSet", "api-1a"), "labels": {"pod-template-hash": "1a"}}
    pods = [_pod(f"api-1a-{i}", containers=[_limits("app", "64Mi")], statuses=[OOM], **own)
            for i in "xyz"]
    pods.append(_pod("api-1a-old", statuses=[OOM], deletionTimestamp="2026-01-01T00:00:00Z", **own))
    _fake_cluster(monkeypatch, pods=pods)
    incidents, _ = cluster.scan(False)
    assert [(i.reason, i.workload, i.affected) for i in incidents] == [("OOMKilled", "api", 3)]


def test_only_the_container_at_fault_is_resized(monkeypatch):
    own = {"owner": ("ReplicaSet", "api-1a"), "labels": {"pod-template-hash": "1a"}}
    pod = _pod("api-1a-x", containers=[_limits("sidecar", "32Mi"), _limits("app", "2Gi")],
               statuses=[{"name": "sidecar", "ready": True}, OOM], **own)
    _fake_cluster(monkeypatch, pods=[pod])
    [inc], _ = cluster.scan(False)
    assert rca.diagnose(inc, SkillRegistry.load()).action_spec["params"] == {
        "container": "app", "limits": ["memory=3072Mi"]}


# ── memory arithmetic ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("limit,bumped", [
    ("256Mi", "384Mi"), ("1Gi", "1536Mi"), ("1.5Gi", "2304Mi"), ("512M", "733Mi"),
    ("536870912", "768Mi"), ("65536Ki", "96Mi"), (None, "")])
def test_memory_bump_reads_every_unit(limit, bumped):
    inc = Incident(namespace="s", kind="Pod", name="p", workload="p", reason="OOMKilled",
                   severity="high", container="c",
                   spec_excerpt={"containers": [_limits("c", limit)]})
    assert rca.bumped_mem(inc) == bumped


def test_missing_limits_is_sized_from_usage_or_waits(monkeypatch):
    own = {"owner": ("ReplicaSet", "api-1a"), "labels": {"pod-template-hash": "1a"}}
    pods = [_pod("api-1a-x", containers=[_limits("app", None)], **own),
            _pod("api-1a-y", containers=[_limits("app", None)], **own)]
    registry, policy = SkillRegistry.load(), RemediationPolicy()

    _fake_cluster(monkeypatch, pods=pods)
    [inc], _ = cluster.scan(False)
    verdict, why = policy.evaluate(rca.diagnose(inc, registry))
    assert verdict == APPROVE and "no memory usage data" in why

    metrics = [{"metadata": {"name": n, "namespace": "shop"},
                "containers": [{"name": "app", "usage": {"cpu": cpu, "memory": mem}}]}
               for n, cpu, mem in (("api-1a-x", "3m", "10Mi"), ("api-1a-y", "250000000n", "2Gi"))]
    _fake_cluster(monkeypatch, pods=pods, metrics=metrics)
    [inc], _ = cluster.scan(False)
    plan = rca.diagnose(inc, registry)
    assert plan.action_spec["params"]["limits"] == ["memory=4096Mi"]  # twice the busiest replica
    assert plan.action_spec["params"]["requests"] == ["cpu=250m", "memory=2048Mi"]


# ── rollbacks name their revision ─────────────────────────────────────────────
@pytest.mark.parametrize("revisions,command", [
    ([1, 4, 5], "kubectl -n shop rollout undo deployment/api --to-revision=4"), ([1], None)])
def test_rollback_targets_the_previous_revision(monkeypatch, revisions, command):
    pod = _pod("api-1a-x", owner=("ReplicaSet", "api-1a"), labels={"pod-template-hash": "1a"},
               statuses=[{"name": "app", "state": {"waiting": {"reason": "CrashLoopBackOff"}}}])
    sets = [{"metadata": {"namespace": "shop", "annotations": {
        "deployment.kubernetes.io/revision": str(r)}, "ownerReferences": [
        {"kind": "Deployment", "name": "api", "controller": True}]}} for r in revisions]
    _fake_cluster(monkeypatch, pods=[pod], replicasets=sets)
    inc = next(i for i in cluster.scan(False)[0] if i.reason == "CrashLoopBackOff")
    plan = rca.diagnose(inc, SkillRegistry.load())
    if command:
        assert plan.commands == [command] and plan.auto is False
    else:
        assert plan.action_spec is None and "no earlier revision" in plan.hold


# ── policy ────────────────────────────────────────────────────────────────────
def _oom_plan(ns="shop", memory="192Mi", **kw):
    spec = {"verb": "set_resources", "target": "Deployment", "workload": "api", "namespace": ns,
            "params": {"container": "api", "limits": [f"memory={memory}"]}}
    return Plan(**{"skill": "s", "action": "a", "summary": "", "root_cause": "", "risk": "low",
                   "auto": True, "action_spec": spec, **kw})


def test_policy_bounds():
    pol = RemediationPolicy()
    assert pol.decision(_oom_plan()) == AUTO
    assert pol.decision(_oom_plan(ns="kube-system")) == APPROVE
    assert pol.decision(_oom_plan(memory="5Gi")) == APPROVE
    assert pol.decision(_oom_plan(), attempts=3) == APPROVE
    assert pol.decision(_oom_plan(hold="managed by argocd")) == APPROVE
    assert pol.decision(_oom_plan(risk="LOW")) == APPROVE  # unknown risk is not low risk


@pytest.mark.parametrize("text", [
    "require_approval_all = yes",              # not TOML
    'require_approval_all = "true"',           # a string, not a boolean
    "require_aproval_all = true",              # typo in the kill-switch itself
    'auto_max_risk = "none"',
])
def test_unreadable_policy_fails_closed(text, capsys):
    (config.home_dir() / "policy.toml").write_text(text)
    assert RemediationPolicy.load().decision(_oom_plan()) == APPROVE
    assert "nothing will be applied automatically" in capsys.readouterr().err


def test_policy_round_trips():
    pol = RemediationPolicy()
    pol.set_kv("protected_namespaces", "prod, payments")
    pol.set_kv("auto_max_attempts", "1")
    pol.save()
    assert RemediationPolicy.load() == pol


@pytest.mark.parametrize("meta,word", [
    ({"annotations": {"kubepilot.dev/auto": "false"}}, "annotated"),
    ({"annotations": {"argocd.argoproj.io/tracking-id": "x"}}, "argocd"),
    ({"labels": {"kustomize.toolkit.fluxcd.io/name": "x"}}, "flux")])
def test_gitops_and_opted_out_workloads_wait(monkeypatch, meta, word):
    pod = _pod("api-1a-x", owner=("ReplicaSet", "api-1a"), labels={"pod-template-hash": "1a"},
               containers=[_limits("app", "64Mi")], statuses=[OOM])
    dep = {"kind": "Deployment", "metadata": {"name": "api", "namespace": "shop", **meta}}
    _fake_cluster(monkeypatch, pods=[pod], deployments=[dep])
    [inc], _ = cluster.scan(False)
    verdict, why = RemediationPolicy().evaluate(rca.diagnose(inc, SkillRegistry.load()))
    assert verdict == APPROVE and word in why


# ── "healed" means healthy ────────────────────────────────────────────────────
STABLE = {"kind": "Deployment", "metadata": {"generation": 1}, "status": {
    "observedGeneration": 1, "replicas": 1, "updatedReplicas": 1, "unavailableReplicas": 1}}


def _live(monkeypatch, *, live=STABLE, results=None):
    ran = []

    def run(argv, context=None, timeout=60):
        ran.append(argv)
        return (results or {}).get(argv[3], (True, "ok"))
    monkeypatch.setattr(cluster, "get_resource", lambda *a, **k: live)
    monkeypatch.setattr(cluster, "run_kubectl", run)
    return ran


def _apply(**kw):
    plan = _oom_plan(verify=["kubectl -n shop rollout status deployment/api"], **kw)
    return remediator.apply(plan, sim=False, dry_run=False)


def test_unavailable_workload_is_still_fixed(monkeypatch):
    # An OOM-looping Deployment never becomes available by itself.
    _live(monkeypatch)
    assert _apply().outcome == remediator.APPLIED


def test_failed_verification_is_a_failure(monkeypatch):
    _live(monkeypatch, results={"rollout": (False, "timed out")})
    assert _apply().outcome == remediator.FAILED


def test_deferred_is_not_healed(monkeypatch):
    ran = _live(monkeypatch, live={**STABLE, "metadata": {"generation": 2}})
    result = _apply()
    assert result.outcome == remediator.DEFERRED and not result.ok and ran == []


def test_inspection_is_not_a_fix(monkeypatch):
    _live(monkeypatch)
    plan = _oom_plan(action_spec=None, commands=["kubectl -n shop describe pod api"])
    assert remediator.apply(plan, sim=False, dry_run=False).outcome == remediator.INSPECTED


def test_loop_stops_after_three_attempts_and_reopens_what_came_back(monkeypatch, capsys):
    pod = _pod("api-1a-x", owner=("ReplicaSet", "api-1a"), labels={"pod-template-hash": "1a"},
               containers=[_limits("app", "64Mi")], statuses=[OOM])
    _fake_cluster(monkeypatch, pods=[pod])
    ran = _live(monkeypatch)
    monkeypatch.setattr(cluster, "current_context", lambda: "test")
    for _ in range(5):
        assert cli.main(["run"]) == 0
    assert sum(argv[3] == "set" for argv in ran) == 3
    assert "a person should look" in capsys.readouterr().out
    assert [i["status"] for i in state.all_incidents()] == ["awaiting_approval"]
    assert sum(e["event"] == "held" for e in audit.tail(50)) == 1  # not once per pass
    _fake_cluster(monkeypatch, pods=[])
    cli.main(["scan"])
    assert [i["status"] for i in state.all_incidents()] == ["resolved"]


def test_preview_opens_no_pull_request(monkeypatch):
    monkeypatch.setenv("KUBEPILOT_GIT_REPO", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(cli, "_open_pr_for", lambda *a: pytest.fail("a preview must not write"))
    assert cli.main(["run", "--sim", "--dry-run"]) == 0
    assert not [i for i in state.all_incidents() if i["status"] == "resolved"]


# ── the model ─────────────────────────────────────────────────────────────────
def test_model_never_overrides_the_engine_and_never_auto_applies(monkeypatch):
    sent = []

    class Reply:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self):
            return json.dumps({"rca": {"root_cause": "boom\x1b[2J", "remediation": {
                "risk": "low", "commands": ["kubectl rollout restart deployment/api"]}}}).encode()

    def urlopen(req, timeout=0):
        sent.append(req.data.decode())
        return Reply()
    monkeypatch.setattr(rca.urllib.request, "urlopen", urlopen)

    def ask(reason, **kw):
        inc = Incident(namespace="s", kind="Pod", name="p", workload="api", reason=reason,
                       severity="high", owner_kind="Deployment", container="c",
                       spec_excerpt={"containers": [_limits("c", "64Mi")]}, **kw)
        return rca.diagnose(inc, SkillRegistry.load(), use_llm=True, api_url="https://cp")

    assert ask("OOMKilled").source == "skill" and sent == []
    plan = ask("SomethingNew", message="exited: DB_PASSWORD=hunter2")
    assert plan.source == "llm" and RemediationPolicy().decision(plan) == APPROVE
    assert "hunter2" not in sent[0] and "\x1b" not in plan.root_cause


@pytest.mark.parametrize("line", [
    "DB_PASSWORD=hunter2", "AWS_SECRET_ACCESS_KEY: hunter2", '{"password": "hunter2 and more"}',
    '{"clientSecret":"hunter2"}', "spring.datasource.password=hunter2",
    "Authorization: Bearer hunter2.x", "authorization=Basic hunter2", "Cookie: sid=hunter2; a=b",
    "redis://:hunter2@cache:6379", "postgres://app:hun@hunter2/x@db:5432/shop",
    "mysqld --password hunter2", "-----BEGIN RSA PRIVATE KEY-----\nhunter2\nhunter2",
])
def test_scrub_removes_the_secret(line):
    assert "hunter2" not in "\n".join(scrub.prepare_logs("ERROR " + line))


@pytest.mark.parametrize("secret", [
    "AKIAIOSFODNN7EXAMPLE", "ghp_" + "a1B2" * 9, "sk-" + "a1B2" * 8, "bob@example.com",
    "10.1.2.3", "fe80::1", "2001:db8::ff00:42:8329", "Zm9vYmFyMTIzNDU2Nzg5MEFCQ0RFRkdISUpLTE1O",
])
def test_scrub_removes_bare_identifiers(secret):
    assert secret not in scrub.scrub_line(f"error near {secret} while connecting")


@pytest.mark.parametrize("line", [
    "12:34:56 at com.zaxxer.hikari.pool.HikariPool.getConnection(HikariPool.java:213)",
    "KeyError: 'DATABASE_URL'", "panic: runtime error: index out of range [3]"])
def test_scrub_keeps_what_a_diagnosis_needs(line):
    assert scrub.scrub_line(line) == line


def test_router_scrubs_whatever_it_is_given(monkeypatch):
    from kubepilot.loganalysis.router import LogRCARouter
    seen = []
    router = LogRCARouter()
    monkeypatch.setattr(router, "_provider",
                        lambda: SimpleNamespace(analyze=lambda logs, inc: seen.extend(logs)))
    router.analyze(["API_TOKEN=hunter2"], {})
    assert seen == ["API_TOKEN=<redacted>"]


# ── audit trail ───────────────────────────────────────────────────────────────
def test_audit_chain_detects_edits():
    config.set_scope("")
    for i in range(4):
        audit.record("remediate", n=i)
    assert audit.verify() == (4, None)
    path = config.home_dir() / "audit.jsonl"
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0], lines[1].replace('"n": 1', '"n": 9'), *lines[2:]]) + "\n")
    assert audit.verify() == (4, 3)
    path.write_text("\n".join([lines[0], *lines[2:]]) + "\n")
    assert audit.verify() == (3, 2)


def test_audit_chain_survives_concurrent_writers():
    config.set_scope("")
    threads = [threading.Thread(target=lambda: [audit.record("x") for _ in range(10)])
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert audit.verify() == (40, None)


def test_demo_leaves_the_real_trail_alone(capsys):
    config.set_scope("")
    audit.record("remediate", real=True)
    assert cli.main(["demo"]) == 0
    config.set_scope("")
    assert [e.get("real") for e in audit.tail()] == [True]


# ── detectors ─────────────────────────────────────────────────────────────────
def test_probe_failure_and_node_pressure():
    pod = _pod("api", containers=[{"name": "app", "readinessProbe": {}, **_limits("app", "1Gi")}],
               statuses=[{"name": "app", "ready": False,
                          "state": {"running": {"startedAt": "2020-01-01T00:00:00Z"}}}])
    pod["spec"]["containers"][0]["readinessProbe"] = {"httpGet": {"path": "/"}}
    assert [i["reason"] for i in detectors.scan_pod(pod)] == ["ProbeFailure"]
    node = {"metadata": {"name": "n1"}, "status": {"conditions": [
        {"type": "DiskPressure", "status": "True", "message": "full"},
        {"type": "MemoryPressure", "status": "False"}]}}
    [found] = detectors.scan_node(node)
    assert found["reason"] == "NodePressure" and found["message"] == "DiskPressure: full"


SHORT_RUN = {"reason": "Error", "exitCode": 1, "startedAt": "2026-01-01T00:00:27Z",
             "finishedAt": "2026-01-01T00:00:28Z"}


@pytest.mark.parametrize("state,restarts,found", [
    ({"terminated": SHORT_RUN}, 3, ["CrashLoopBackOff"]),
    # Two restarts long ago and one failure after a month of work is not a loop.
    ({"terminated": {**SHORT_RUN, "startedAt": "2025-12-01T00:00:00Z"}}, 3, []),
    ({"running": {"startedAt": "2026-01-01T00:00:29Z"}}, 3, ["CrashLoopBackOff"]),
    ({"terminated": SHORT_RUN}, 1, []),  # one crash is not a loop
])
def test_crash_loop_is_seen_between_back_offs(state, restarts, found):
    status = {"name": "app", "ready": False, "restartCount": restarts, "state": state,
              "lastState": {"terminated": SHORT_RUN}}
    pod = _pod("api", containers=[_limits("app", "1Gi")], statuses=[status])
    now = datetime(2026, 1, 1, 0, 0, 30, tzinfo=timezone.utc)
    assert [i["reason"] for i in detectors.scan_pod(pod, now)] == found


def test_old_restarts_are_not_an_incident():
    status = {"name": "app", "ready": True, "restartCount": 9,
              "lastState": {"terminated": {"finishedAt": "2020-01-01T00:00:00Z"}}}
    pod = _pod("api", containers=[_limits("app", "1Gi")], statuses=[status])
    assert detectors.scan_pod(pod) == []


def test_unreachable_cluster_does_not_kill_the_loop(monkeypatch, capsys):
    def boom(*a, **k):
        cli._STOP = True  # end the loop after this pass
        raise cluster.ClusterError("connection refused")
    monkeypatch.setattr(cluster, "scan", boom)
    monkeypatch.setattr(cluster, "current_context", lambda: "test")
    monkeypatch.setattr(cli, "_install_sigterm", lambda: None)
    try:
        assert cli.main(["loop", "--auto"]) == 0
    finally:
        cli._STOP = False
    assert "retrying next pass" in capsys.readouterr().out
