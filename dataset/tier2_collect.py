"""Tier 2 — harvest REAL crash logs from a live (kind) cluster.

Shells ``kubectl`` (cross-platform, no extra deps), finds pods that are crash-looping,
errored, or OOMKilled, captures the previous container's logs, tags each with its
``dataset/framework`` label, and writes unlabeled RawSamples. Pair with
``tier2_chaos/workloads.yaml`` + chaos experiments.

    python -m dataset.tier2_collect --namespace chaos-lab --wait 60
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time

from .common import RAW, RawSample, dedup, write_jsonl

_BAD_WAITING = {"CrashLoopBackOff", "Error", "RunContainerError", "CreateContainerConfigError"}
_BAD_TERMINATED = {"Error", "OOMKilled", "ContainerCannotRun"}


def _kubectl_json(args: list[str], context: str | None) -> dict:
    cmd = ["kubectl", *args, "-o", "json"]
    if context:
        cmd += ["--context", context]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "kubectl failed")
    return json.loads(out.stdout or "{}")


def _logs(namespace: str, pod: str, container: str, context: str | None) -> str:
    base = ["kubectl", "-n", namespace, "logs", pod, "-c", container, "--tail=200"]
    if context:
        base += ["--context", context]
    prev = subprocess.run([*base, "--previous"], capture_output=True, text=True, timeout=30)
    if prev.returncode == 0 and prev.stdout.strip():
        return prev.stdout
    cur = subprocess.run(base, capture_output=True, text=True, timeout=30)
    return cur.stdout if cur.returncode == 0 else ""


def _reason_for(cs: dict) -> str | None:
    waiting = ((cs.get("state") or {}).get("waiting") or {}).get("reason")
    if waiting in _BAD_WAITING:
        return waiting
    term = ((cs.get("lastState") or {}).get("terminated") or {})
    if term.get("reason") in _BAD_TERMINATED or (term.get("exitCode") or 0) not in (0, None):
        return term.get("reason") or f"Exit{term.get('exitCode')}"
    return None


def collect(namespace: str, context: str | None) -> list[RawSample]:
    pods = _kubectl_json(["get", "pods", "-n", namespace], context).get("items", [])
    samples: list[RawSample] = []
    for pod in pods:
        meta = pod.get("metadata", {})
        name = meta.get("name", "")
        framework = (meta.get("labels", {}) or {}).get("dataset/framework", "unknown")
        for cs in (pod.get("status", {}) or {}).get("containerStatuses", []) or []:
            reason = _reason_for(cs)
            if not reason:
                continue
            log = _logs(namespace, name, cs.get("name", ""), context)
            if log.strip():
                samples.append(RawSample(
                    log=log, source="chaos", framework=framework,
                    reason_hint=reason, url=f"chaos://{namespace}/{name}",
                    meta={"container": cs.get("name")},
                ))
    return samples


def main() -> int:
    ap = argparse.ArgumentParser(description="Harvest real crash logs from a kind cluster.")
    ap.add_argument("--namespace", default="chaos-lab")
    ap.add_argument("--context", default=None)
    ap.add_argument("--wait", type=int, default=0, help="seconds to let workloads crash first")
    args = ap.parse_args()

    if args.wait:
        print(f"waiting {args.wait}s for workloads to crash…")
        time.sleep(args.wait)
    print(f"harvesting crashed pods in namespace {args.namespace!r}…")
    try:
        samples = collect(args.namespace, args.context)
    except (RuntimeError, FileNotFoundError) as exc:
        print(f"error: {exc}\ntip: is the kind cluster up and kubectl pointed at it?")
        return 2
    out = RAW / "chaos.jsonl"
    n = write_jsonl(out, dedup([s.to_dict() for s in samples]))
    print(f"wrote {n} deduped real-crash samples -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
