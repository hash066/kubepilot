#!/usr/bin/env bash
# End-to-end test on a throwaway kind cluster. CI runs this on every pull request.
#
# Deploys KubePilot with its real ServiceAccount, breaks things, and checks the cluster
# itself (not KubePilot's own opinion) for what was fixed and what was left alone.
#
#   ./deploy/smoke-test.sh            # build, test, tear down   (needs docker, kind, kubectl)
#   KEEP=1 ./deploy/smoke-test.sh     # leave the cluster up for inspection
#   REUSE=1 ./deploy/smoke-test.sh    # use the current kubectl context, image already loaded
set -euo pipefail

IMAGE="ghcr.io/hash066/kubepilot:v0.1.0"
CLUSTER="kubepilot-smoke"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
NS=kubepilot-demo
fail=0

pass() { printf '\033[32mPASS\033[0m  %s\n' "$*"; }
miss() { printf '\033[31mFAIL\033[0m  %s\n' "$*"; fail=1; }
step() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }
check() { if [ "$2" = "$3" ]; then pass "$1"; else miss "$1 (expected '$2', got '$3')"; fi; }
# until_true SECONDS COMMAND...
until_true() { local end=$((SECONDS + $1)); shift; until "$@"; do [ $SECONDS -lt $end ] || return 1; sleep 2; done; }

if [ "${REUSE:-0}" != 1 ]; then
  trap '[ "${KEEP:-0}" = 1 ] || kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true' EXIT
  step "Build image, create cluster"
  docker build -q -t "$IMAGE" "$ROOT"
  kind create cluster --name "$CLUSTER" --wait 120s
  kind load docker-image "$IMAGE" --name "$CLUSTER"
fi

kp() { kubectl -n kubepilot-system exec deploy/kubepilot -- kubepilot "$@"; }
# The memory limit, "unset", or "lookup failed", so that a missing workload never passes.
limit() {
  local out
  out="$(kubectl -n "$NS" get "$1" -o jsonpath="{.spec.template.spec.containers[?(@.name=='$2')]['name','resources.limits.memory']}")" || { echo "lookup failed"; return; }
  case "$out" in "$2") echo unset ;; "$2 "*) echo "${out#"$2" }" ;; *) echo "lookup failed" ;; esac
}
ready() { [ "$(kubectl -n "$NS" get deploy "$1" -o jsonpath='{.status.readyReplicas}/{.status.updatedReplicas}')" = "$2/$2" ]; }
incident() { kp incidents --json --limit 100 | python3 -c '
import json, sys
name, field = sys.argv[1:]
hits = [i for i in json.load(sys.stdin) if name in (i["workload"], i["name"])]
print((hits[0]["reason"] + " " + hits[0]["status"] if field == "state" else hits[0]["id"]) if hits else "none")' "$1" "${2:-state}"; }
is() { [ "$(incident "$1")" = "$2" ]; }

# Usage data would let KubePilot size limits by itself and would repair the blind autoscaler.
if kubectl get apiservice v1beta1.metrics.k8s.io >/dev/null 2>&1; then
  echo "This test expects a cluster without metrics-server." >&2; exit 2
fi

step "Break things"
kubectl apply -f "$ROOT/deploy/examples/broken-workloads.yaml" >/dev/null
# A deploy that goes wrong: revision 1 works, revision 2 has an image that does not exist.
kubectl -n "$NS" create deployment bad-image --image=nginx:1.27-alpine >/dev/null
kubectl -n "$NS" set resources deploy/bad-image --limits=memory=64Mi >/dev/null
kubectl -n "$NS" rollout status deploy/bad-image --timeout=120s >/dev/null
kubectl -n "$NS" set image deploy/bad-image nginx=nginx:does-not-exist-9999 >/dev/null
until_true 90 sh -c "kubectl -n $NS get pods -l app=oom-app -o jsonpath='{..lastState.terminated.reason}' | grep -q OOMKilled" \
  || miss "the oom-app never ran out of memory, so this run proves nothing"

step "Deploy KubePilot"
kubectl apply -k "$ROOT/deploy/" >/dev/null
kubectl -n kubepilot-system rollout status deploy/kubepilot --timeout=120s

step "It fixes what it may fix"
if until_true 120 ready oom-app 2; then pass "oom-app: out of memory → running, 2/2 ready"
else miss "oom-app is still down"; fi
check "oom-app: memory limit raised by 50%" 96Mi "$(limit deploy/oom-app app)"

step "It asks about the rest"
while read -r name reason; do
  if until_true 90 is "$name" "$reason awaiting_approval"; then pass "$name: $reason, waiting for a human"
  else miss "$name: expected $reason awaiting_approval, got $(incident "$name")"; fi
done <<LIST
web-nolimits MissingLimits
legacy-privileged PrivilegedPod
crasher CrashLoopBackOff
missing-config CreateContainerConfigError
too-big Unschedulable
bad-hpa HPAMisconfigured
bad-image ImagePullBackOff
LIST

step "It leaves the bystanders alone"
check "shop keeps its 1Gi (shop-db is a different workload)" 1Gi "$(limit deploy/shop web)"
check "shop-db opted out: it still has no limit" unset "$(limit sts/shop-db db)"
check "shop-db was reported all the same" "MissingLimits awaiting_approval" "$(incident shop-db)"
check "with-sidecar: the app keeps its 2Gi" 2Gi "$(limit deploy/with-sidecar app)"

step "A human approves the rollback"
kp fix "$(incident bad-image id)" --yes | tail -3
if until_true 60 ready bad-image 1; then pass "bad-image: back on a working image"; else miss "bad-image was not rolled back"; fi

step "RBAC refuses what the code refuses"
SA=system:serviceaccount:kubepilot-system:kubepilot
for what in "delete deployments" "create pods" "create pods/exec" "get secrets" "update deployments" "patch nodes"; do
  # shellcheck disable=SC2086
  check "cannot $what" no "$(kubectl auth can-i $what --as=$SA -A 2>/dev/null || true)"
done

step "The kill-switch works without a restart"
kubectl -n kubepilot-system get cm kubepilot-config -o yaml \
  | sed 's/require_approval_all = false/require_approval_all = true/' | kubectl apply -f - >/dev/null 2>&1
if until_true 120 sh -c "kubectl -n kubepilot-system exec deploy/kubepilot -- kubepilot policy show --json | grep -q '\"require_approval_all\": true'"
then pass "the running pod sees require_approval_all"; else miss "the running pod does not see the kill-switch"; fi
# The same fault that was repaired automatically above, now with the switch on.
kubectl -n "$NS" get deploy oom-app -o json | python3 -c '
import json, sys
d = json.load(sys.stdin)
spec = d["spec"]
spec["replicas"] = 1
spec["selector"]["matchLabels"] = spec["template"]["metadata"]["labels"] = {"app": "late-oom"}
spec["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"] = "64Mi"
print(json.dumps({"apiVersion": "apps/v1", "kind": "Deployment", "spec": spec,
                  "metadata": {"name": "late-oom", "namespace": d["metadata"]["namespace"]}}))' | kubectl apply -f - >/dev/null
if until_true 120 is late-oom "OOMKilled awaiting_approval"; then pass "late-oom: the loop now asks first"
else miss "late-oom: expected OOMKilled awaiting_approval, got $(incident late-oom)"; fi
check "late-oom: not changed" 64Mi "$(limit deploy/late-oom app)"

step "The audit trail is intact"
if kp audit --verify; then pass "hash chain verifies"; else miss "audit chain is broken"; fi

step "Result"
if [ "$fail" = 0 ]; then pass "all checks"; else
  kubectl -n kubepilot-system logs deploy/kubepilot --tail=80 || true
  miss "see above"
fi
exit "$fail"
