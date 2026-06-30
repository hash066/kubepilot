#!/usr/bin/env bash
# End-to-end smoke test on a throwaway kind cluster — the launch gate.
# Proves: the image runs in-cluster, RBAC + the kubeconfig shim work, a low-risk fix
# auto-applies, and high/medium fixes are detected + routed (PR if a token is configured,
# else queued). Requires: docker, kind, kubectl.
#
#   ./deploy/smoke-test.sh            # build, test, tear down
#   KEEP=1 ./deploy/smoke-test.sh     # leave the cluster up for inspection
set -euo pipefail

IMAGE="ghcr.io/hash066/kubepilot:v0.1.0"
CLUSTER="kubepilot-smoke"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
KEEP="${KEEP:-0}"

red()   { printf '\033[31m%s\033[0m\n' "$*"; }
green() { printf '\033[32m%s\033[0m\n' "$*"; }
step()  { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

for bin in docker kind kubectl; do
  command -v "$bin" >/dev/null || { red "missing prerequisite: $bin"; exit 1; }
done

cleanup() { [ "$KEEP" = "1" ] || kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

step "Build image"
docker build -t "$IMAGE" "$ROOT"

step "Create kind cluster + load image"
kind create cluster --name "$CLUSTER" >/dev/null
kind load docker-image "$IMAGE" --name "$CLUSTER"

step "Deploy KubePilot"
kubectl apply -k "$ROOT/deploy/"
kubectl -n kubepilot-system rollout status deploy/kubepilot --timeout=120s

step "Apply broken workloads"
kubectl apply -f "$ROOT/deploy/examples/broken-workloads.yaml"
echo "waiting 90s for workloads to break and KubePilot to act…"
sleep 90

step "KubePilot pod log (tail)"
kubectl -n kubepilot-system logs deploy/kubepilot --tail=60 || true

step "Assertions"
fail=0

# 1) Low-risk auto-heal: web-nolimits must have gained resource limits.
limits="$(kubectl -n kubepilot-demo get deploy web-nolimits \
  -o jsonpath='{.spec.template.spec.containers[0].resources.limits}' 2>/dev/null || true)"
if [ -n "$limits" ]; then green "PASS  auto-heal: web-nolimits limits set → $limits"
else red "FAIL  auto-heal: web-nolimits still has no limits"; fail=1; fi

# 2) Detection + routing of the high/medium declarative fixes shows up in the audit log.
logs="$(kubectl -n kubepilot-system logs deploy/kubepilot --tail=400 2>/dev/null || true)"
for needle in PrivilegedPod HPAMisconfigured kubepilot_audit; do
  if grep -q "$needle" <<<"$logs"; then green "PASS  saw '$needle' in pod log"
  else red "FAIL  '$needle' not seen in pod log"; fail=1; fi
done

step "Result"
if [ "$fail" = 0 ]; then green "SMOKE TEST PASSED ✓"; else red "SMOKE TEST FAILED ✗"; fi
[ "$KEEP" = "1" ] && echo "cluster kept: kubectl --context kind-$CLUSTER ... (kind delete cluster --name $CLUSTER to remove)"
exit "$fail"
