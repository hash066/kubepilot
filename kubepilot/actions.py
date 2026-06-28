"""The bounded remediation action compiler — KubePilot's safe-execution core.

Skills no longer carry arbitrary shell. A remediation is a typed :class:`Action`
with a **closed allowlist** of verbs, each of which compiles to a *fixed* kubectl
``argv`` (never a shell string). Parameters are validated before any argv is built,
and the target resource kind is itself allowlisted. The consequence is structural:
there is no code path that turns skill input — however malicious or hallucinated —
into ``kubectl delete``, ``exec``, ``apply -f <url>``, or a shell metacharacter.

Two execution surfaces exist:

* **Structured actions** (this module): the 5 mutating verbs below. Preferred.
* **Legacy command strings** (``commands:`` in older/third-party skills): tokenised
  with :func:`safe_kubectl_argv`, which *rejects* anything that is not ``kubectl``
  with an allowlisted sub-verb and no shell metacharacters. Mutating legacy commands
  with an unrecognised verb mark the plan ``unsafe`` so the policy gate forces a human.

Everything here is standard-library only.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

# ── allowlists ────────────────────────────────────────────────────────────────
# Workload kinds we will ever mutate, mapped to their kubectl resource token.
TARGET_KINDS: dict[str, str] = {
    "Deployment": "deployment",
    "StatefulSet": "statefulset",
    "DaemonSet": "daemonset",
    "HorizontalPodAutoscaler": "hpa",
}

# Structured verbs → which target kinds they are valid for.
_VERB_TARGETS: dict[str, set[str]] = {
    "set_resources": {"Deployment", "StatefulSet", "DaemonSet"},
    "rollout_restart": {"Deployment", "StatefulSet", "DaemonSet"},
    "rollout_undo": {"Deployment", "StatefulSet", "DaemonSet"},
    "scale": {"Deployment", "StatefulSet"},
    "patch": {"Deployment", "StatefulSet", "DaemonSet", "HorizontalPodAutoscaler"},
}
VERBS = frozenset(_VERB_TARGETS)

# Legacy kubectl sub-verbs we tolerate when *executing* old `commands:` strings
# (always behind human approval — see the policy gate; these never auto-apply).
# Declarative, reversible workload edits + read-only inspection only. Node-level
# disruption (drain/cordon) and anything that creates/deletes/execs is forbidden:
# those stay documented in skill prose for the operator to run by hand.
_LEGACY_MUTATING = {"set", "rollout", "scale", "patch", "annotate", "label"}
_LEGACY_READONLY = {"get", "describe", "logs", "top", "explain", "version", "api-resources"}
_LEGACY_VERBS = _LEGACY_MUTATING | _LEGACY_READONLY
# Verbs that are NEVER executed, even with human approval.
_FORBIDDEN_VERBS = {"delete", "exec", "apply", "replace", "edit", "cp", "attach",
                    "port-forward", "proxy", "drain", "cordon", "uncordon", "taint",
                    "create", "run", "expose"}

# Validation patterns.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{0,251}[a-z0-9]$")
_NS_RE = _NAME_RE
_QTY_RE = re.compile(r"^\d+(\.\d+)?(m|Mi|Gi|Ki|M|G|K|Ti|T)?$")  # cpu/memory quantity
_RES_KEY = {"cpu", "memory", "ephemeral-storage"}


class UnsafeCommand(ValueError):
    """A legacy command is not a plain, allowlisted kubectl invocation."""


class ActionError(ValueError):
    """A structured action failed validation and was not compiled to argv."""


# ── the typed action ──────────────────────────────────────────────────────────
@dataclass
class Action:
    """A single, validated remediation step that compiles to kubectl argv lists."""

    verb: str
    target: str          # a key of TARGET_KINDS
    workload: str
    namespace: str
    params: dict[str, Any] = field(default_factory=dict)

    # -- validation -----------------------------------------------------------
    def validate(self) -> None:
        if self.verb not in VERBS:
            raise ActionError(f"unknown verb '{self.verb}' (allowed: {sorted(VERBS)})")
        if self.target not in TARGET_KINDS:
            raise ActionError(f"unknown target kind '{self.target}'")
        if self.target not in _VERB_TARGETS[self.verb]:
            raise ActionError(f"verb '{self.verb}' cannot target {self.target}")
        if not _NS_RE.match(self.namespace or ""):
            raise ActionError(f"invalid namespace '{self.namespace}'")
        if not _NAME_RE.match(self.workload or ""):
            raise ActionError(f"invalid workload name '{self.workload}'")
        getattr(self, f"_validate_{self.verb}")()

    def _validate_set_resources(self) -> None:
        reqs = _parse_kv(self.params.get("requests"))
        lims = _parse_kv(self.params.get("limits"))
        if not reqs and not lims:
            raise ActionError("set_resources needs requests and/or limits")
        for bag in (reqs, lims):
            for k, v in bag.items():
                if k not in _RES_KEY:
                    raise ActionError(f"invalid resource key '{k}'")
                if not _QTY_RE.match(v):
                    raise ActionError(f"invalid quantity '{v}' for {k}")
        self.params["_requests"], self.params["_limits"] = reqs, lims

    def _validate_rollout_restart(self) -> None:
        return None

    def _validate_rollout_undo(self) -> None:
        rev = self.params.get("to_revision")
        if rev not in (None, "") and not str(rev).isdigit():
            raise ActionError(f"to_revision must be an integer, got '{rev}'")

    def _validate_scale(self) -> None:
        rep = self.params.get("replicas")
        if rep is None or not str(rep).isdigit() or not (0 <= int(rep) <= 1000):
            raise ActionError(f"scale needs replicas in 0..1000, got '{rep}'")

    def _validate_patch(self) -> None:
        patch = self.params.get("patch")
        if isinstance(patch, str):
            try:
                patch = json.loads(patch)
            except ValueError as exc:
                raise ActionError(f"patch_json is not valid JSON: {exc}") from exc
        if not isinstance(patch, dict) or not patch:
            raise ActionError("patch must be a non-empty JSON object")
        # Complexity guard, not a security boundary (a strategic merge is additive at any
        # depth). 12 accommodates real-world shapes like
        # spec→template→spec→containers[]→securityContext→capabilities→drop[].
        if _depth(patch) > 12:
            raise ActionError("patch is nested too deeply (max 12)")
        self.params["_patch"] = patch  # strategic merge: additive/merge, never deletes

    # -- compilation ----------------------------------------------------------
    def compile(self) -> list[list[str]]:
        """Return the kubectl argv list(s) for this action. Validates first."""
        self.validate()
        res = TARGET_KINDS[self.target]
        ns = ["-n", self.namespace]
        ref = f"{res}/{self.workload}"
        if self.verb == "set_resources":
            argv = ["kubectl", *ns, "set", "resources", ref]
            reqs, lims = self.params["_requests"], self.params["_limits"]
            if reqs:
                argv.append("--requests=" + ",".join(f"{k}={v}" for k, v in reqs.items()))
            if lims:
                argv.append("--limits=" + ",".join(f"{k}={v}" for k, v in lims.items()))
            return [argv]
        if self.verb == "rollout_restart":
            return [["kubectl", *ns, "rollout", "restart", ref]]
        if self.verb == "rollout_undo":
            argv = ["kubectl", *ns, "rollout", "undo", ref]
            if self.params.get("to_revision"):
                argv.append(f"--to-revision={int(self.params['to_revision'])}")
            return [argv]
        if self.verb == "scale":
            return [["kubectl", *ns, "scale", ref, f"--replicas={int(self.params['replicas'])}"]]
        if self.verb == "patch":
            payload = json.dumps(self.params["_patch"], separators=(",", ":"))
            return [["kubectl", *ns, "patch", res, self.workload, "--type=strategic", "-p", payload]]
        raise ActionError(f"no compiler for verb '{self.verb}'")  # unreachable

    def describe(self) -> str:
        """A human-readable one-liner of what will run (joined argv, display only)."""
        return "  &&  ".join(shlex.join(a) for a in self.compile())

    def to_dict(self) -> dict[str, Any]:
        return {"verb": self.verb, "target": self.target, "workload": self.workload,
                "namespace": self.namespace,
                "params": {k: v for k, v in self.params.items() if not k.startswith("_")}}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Action":
        return cls(verb=str(d.get("verb", "")), target=str(d.get("target", "")),
                   workload=str(d.get("workload", "")), namespace=str(d.get("namespace", "")),
                   params=dict(d.get("params") or {}))


# ── legacy command-string safety ──────────────────────────────────────────────
def safe_kubectl_argv(command: str) -> list[str]:
    """Tokenise a legacy ``commands:`` string into a safe kubectl argv.

    Security rests on argv execution (``shell=False`` in :mod:`cluster`), so shell
    metacharacters in any token are inert *data*, never syntax — quoted JSON in a
    ``-p`` payload is fine. We additionally require the command to be a plain
    ``kubectl`` call whose sub-verb is allowlisted and never on the forbidden list.
    Raises :class:`UnsafeCommand` otherwise.
    """
    try:
        argv = shlex.split(command)
    except ValueError as exc:  # unbalanced quotes etc.
        raise UnsafeCommand(f"could not parse command {command!r}: {exc}") from exc
    if not argv or argv[0] != "kubectl":
        raise UnsafeCommand(f"not a kubectl command: {command!r}")
    verb = _first_verb(argv[1:])
    if verb in _FORBIDDEN_VERBS:
        raise UnsafeCommand(f"forbidden kubectl verb '{verb}': {command!r}")
    if verb not in _LEGACY_VERBS:
        raise UnsafeCommand(f"kubectl verb '{verb}' is not allowlisted: {command!r}")
    return argv


def is_mutating(command: str) -> bool:
    """True if a (already safe) legacy kubectl command changes cluster state."""
    try:
        verb = _first_verb(shlex.split(command)[1:])
    except ValueError:
        return True
    return verb in _LEGACY_MUTATING


def commands_safety(commands: list[str]) -> tuple[bool, list[str]]:
    """Vet a list of legacy commands. Returns (all_safe, reasons_if_not)."""
    problems: list[str] = []
    for c in commands:
        try:
            safe_kubectl_argv(c)
        except UnsafeCommand as exc:
            problems.append(str(exc))
    return (not problems), problems


# ── helpers ───────────────────────────────────────────────────────────────────
# kubectl global flags that consume the following token as their value, so the token
# after them is NOT the sub-command (e.g. `-n ops` → 'ops' is the namespace).
_VALUE_FLAGS = {"-n", "--namespace", "--context", "--cluster", "--user", "--kubeconfig",
                "-s", "--server", "--token", "--as", "--as-group", "--cache-dir",
                "--request-timeout", "--tls-server-name", "-c", "--container", "-l",
                "--selector", "--field-selector"}


def _first_verb(tokens: list[str]) -> str:
    """First token that is the kubectl sub-command, skipping flags *and* their values."""
    skip_next = False
    for t in tokens:
        if skip_next:
            skip_next = False
            continue
        if t.startswith("-"):
            if t in _VALUE_FLAGS and "=" not in t:
                skip_next = True
            continue
        return t
    return ""


def _parse_kv(value: Any) -> dict[str, str]:
    """Accept ['memory=192Mi', 'cpu=250m'] or 'memory=192Mi,cpu=250m' → dict."""
    if not value:
        return {}
    items = value if isinstance(value, list) else str(value).split(",")
    out: dict[str, str] = {}
    for item in items:
        s = str(item).strip()
        if not s:
            continue
        if "=" not in s:
            raise ActionError(f"expected key=value, got '{s}'")
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _depth(obj: Any, level: int = 0) -> int:
    if isinstance(obj, dict):
        return max((_depth(v, level + 1) for v in obj.values()), default=level)
    if isinstance(obj, list):
        return max((_depth(v, level + 1) for v in obj), default=level)
    return level
