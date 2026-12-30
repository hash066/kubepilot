"""The bounded remediation action compiler — KubePilot's safe-execution core.

Skills no longer carry arbitrary shell. A remediation is a typed :class:`Action`
with a **closed allowlist** of verbs, each of which compiles to a *fixed* kubectl
``argv`` (never a shell string). Parameters are validated before any argv is built,
and the target resource kind is itself allowlisted. The consequence is structural:
there is no code path that turns skill input — however malicious or hallucinated —
into ``kubectl delete``, ``exec``, ``apply -f <url>``, or a shell metacharacter.

Two execution surfaces exist:

* **Structured actions** (this module): the 5 mutating verbs below. Preferred, and the
  only thing that can ever auto-apply.
* **Command strings** (``commands:`` in manual/third-party skills, or proposed by a
  model): vetted by :func:`safe_kubectl_argv`. They always need human approval, and even
  then a mutating string is only accepted if it is one of the same five operations on the
  same four kinds. There is no wider path that approval unlocks.

Everything here is standard-library only.
"""

from __future__ import annotations

import json
import math
import re
import shlex
from dataclasses import dataclass, field
from fractions import Fraction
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

# Command strings: read-only inspection plus the same five mutations, nothing else.
_READONLY_VERBS = {"get", "describe", "logs", "top", "explain", "version", "api-resources"}
_READONLY_ROLLOUT = {"status", "history"}
_MUTATING_VERBS = {"set", "rollout", "scale", "patch"}
_ALLOWED_VERBS = _READONLY_VERBS | _MUTATING_VERBS
# Named only for a clearer refusal message; anything off the allowlist is refused anyway.
_FORBIDDEN_VERBS = {"delete", "exec", "apply", "replace", "edit", "cp", "attach",
                    "port-forward", "proxy", "drain", "cordon", "uncordon", "taint",
                    "create", "run", "expose", "debug", "annotate", "label"}
# The only flags allowed *before* the sub-verb. Anything else is refused rather than
# skipped: guessing which flags take a value is how `kubectl --password get delete pod x`
# gets read as a harmless `get`.
_LEADING_FLAGS = {"-n", "--namespace"}
# Flags that change who we are, which cluster we talk to, or read input from elsewhere.
_FORBIDDEN_FLAGS = {"--kubeconfig", "--server", "-s", "--token", "--user", "--cluster", "--context",
                    "--as", "--as-group", "--as-uid", "--username", "--password",
                    "--client-certificate", "--client-key", "--certificate-authority",
                    "--insecure-skip-tls-verify", "--tls-server-name", "--raw",
                    "-f", "--filename", "-k", "--kustomize", "--patch-file", "--all",
                    "--subresource", "-w", "--watch"}
_KIND_ALIASES = {
    "deployment": "Deployment", "deployments": "Deployment", "deploy": "Deployment",
    "statefulset": "StatefulSet", "statefulsets": "StatefulSet", "sts": "StatefulSet",
    "daemonset": "DaemonSet", "daemonsets": "DaemonSet", "ds": "DaemonSet",
    "hpa": "HorizontalPodAutoscaler", "horizontalpodautoscaler": "HorizontalPodAutoscaler",
    "horizontalpodautoscalers": "HorizontalPodAutoscaler",
}

# Validation patterns (always used with fullmatch: `$` would accept a trailing newline).
_NAME_RE = re.compile(r"[a-z0-9]([a-z0-9.\-]{0,251}[a-z0-9])?")
_CPU_RE = re.compile(r"[0-9]{1,9}m|[0-9]{1,6}(\.[0-9]{1,3})?")
_MEM_RE = re.compile(r"([0-9]{1,18}(?:\.[0-9]{1,9})?)(Ki|Mi|Gi|Ti|k|M|G|T)?")
_MEM_UNITS = {None: 1, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40,
              "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12}
_RES_KEY = {"cpu", "memory", "ephemeral-storage"}


class UnsafeCommand(ValueError):
    """A legacy command is not a plain, allowlisted kubectl invocation."""


class ActionError(ValueError):
    """A structured action failed validation and was not compiled to argv."""


def parse_memory(value: Any) -> int | None:
    """A Kubernetes memory quantity in bytes, or ``None`` if it is not one we understand."""
    m = _MEM_RE.fullmatch(str(value).strip())
    return math.ceil(Fraction(m.group(1)) * _MEM_UNITS[m.group(2)]) if m else None


def _check_resources(bag: dict[str, Any]) -> None:
    for k, v in bag.items():
        if k not in _RES_KEY:
            raise ActionError(f"invalid resource key '{k}'")
        if k == "cpu":
            if not _CPU_RE.fullmatch(str(v)):
                raise ActionError(f"invalid quantity '{v}' for {k}")
        # A memory value under 1Mi is always a typo (`512m` is half a byte, `512` is 512 bytes).
        elif (parse_memory(v) or 0) < 2**20:
            raise ActionError(f"invalid quantity '{v}' for {k}")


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
        if not _NAME_RE.fullmatch(self.namespace or ""):
            raise ActionError(f"invalid namespace '{self.namespace}'")
        if not _NAME_RE.fullmatch(self.workload or ""):
            raise ActionError(f"invalid workload name '{self.workload}'")
        getattr(self, f"_validate_{self.verb}")()

    def _validate_set_resources(self) -> None:
        reqs = parse_kv(self.params.get("requests"))
        lims = parse_kv(self.params.get("limits"))
        if not reqs and not lims:
            raise ActionError("set_resources needs requests and/or limits")
        for bag in (reqs, lims):
            _check_resources(bag)
        # Without a container name `kubectl set resources` rewrites *every* container in the
        # pod, so a fix aimed at a sidecar would also resize the main app.
        container = self.params.get("container")
        if not isinstance(container, str) or not _NAME_RE.fullmatch(container):
            raise ActionError("set_resources needs the container it applies to")
        self.params["_requests"], self.params["_limits"] = reqs, lims

    def _validate_rollout_restart(self) -> None:
        return None

    def _validate_rollout_undo(self) -> None:
        rev = self.params.get("to_revision")
        # 0 means "the previous one" to kubectl, which toggles when repeated.
        if rev not in (None, "") and not re.fullmatch(r"[1-9][0-9]{0,8}", str(rev)):
            raise ActionError(f"to_revision must be a positive integer, got '{rev}'")

    def _validate_scale(self) -> None:
        rep = self.params.get("replicas")
        if not re.fullmatch(r"[0-9]{1,4}", str(rep)) or not 1 <= int(rep) <= 1000:
            raise ActionError(f"scale needs replicas in 1..1000, got '{rep}'")

    def _validate_patch(self) -> None:
        patch = self.params.get("patch")
        if isinstance(patch, str):
            try:
                patch = json.loads(patch)
            except ValueError as exc:
                raise ActionError(f"patch_json is not valid JSON: {exc}") from exc
        if not isinstance(patch, dict) or not patch:
            raise ActionError("patch must be a non-empty JSON object")
        if self.target == "HorizontalPodAutoscaler":
            _check_hpa_patch(patch)
        else:
            _check_workload_patch(patch)
        self.params["_patch"] = patch

    # -- compilation ----------------------------------------------------------
    def compile(self) -> list[list[str]]:
        """Return the kubectl argv list(s) for this action. Validates first."""
        self.validate()
        res = TARGET_KINDS[self.target]
        ns = ["-n", self.namespace]
        ref = f"{res}/{self.workload}"
        if self.verb == "set_resources":
            argv = ["kubectl", *ns, "set", "resources", ref, "-c", self.params["container"]]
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

    def memory_values(self) -> list[str]:
        """Every memory request and limit this (validated) action would set."""
        bags = [self.params.get("_requests"), self.params.get("_limits")]
        if self.verb == "patch" and self.target != "HorizontalPodAutoscaler":
            for c in self.params["_patch"]["spec"]["template"]["spec"]["containers"]:
                bags += (c.get("resources") or {}).values()
        return [str(bag["memory"]) for bag in bags if bag and "memory" in bag]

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


# ── what a patch may contain ──────────────────────────────────────────────────
# A strategic-merge patch is powerful: it can swap an image, add a hostPath, or *delete*
# list entries with `$patch: delete`. So a patch is not "any JSON": it is an allowlist of
# fields, and the security fields only accept their hardened value. An image, a command,
# an env var or a volume cannot be expressed here at all.
_HARDEN_ONLY = {"privileged": False, "allowPrivilegeEscalation": False,
                "runAsNonRoot": True, "readOnlyRootFilesystem": True}
_PROBES = {"readinessProbe", "livenessProbe", "startupProbe"}
_PROBE_TIMINGS = {"initialDelaySeconds", "periodSeconds", "timeoutSeconds",
                  "failureThreshold", "successThreshold"}


def _is_int(v: Any, low: int, high: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and low <= v <= high


def _only(obj: Any, allowed: set[str], where: str) -> dict[str, Any]:
    if not isinstance(obj, dict) or not obj:
        raise ActionError(f"patch: {where} must be a non-empty object")
    extra = sorted(set(obj) - allowed)
    if extra:
        raise ActionError(f"patch: field(s) {extra} not allowed in {where}")
    return obj


def _check_hpa_patch(patch: dict[str, Any]) -> None:
    spec = _only(_only(patch, {"spec"}, "patch")["spec"], {"minReplicas", "maxReplicas"}, "spec")
    if not all(_is_int(v, 1, 1000) for v in spec.values()):
        raise ActionError("patch: replica bounds must be integers in 1..1000")
    if spec.get("minReplicas", 1) > spec.get("maxReplicas", 1000):
        raise ActionError("patch: minReplicas is greater than maxReplicas")


def _check_workload_patch(patch: dict[str, Any]) -> None:
    node: Any = patch
    for key in ("spec", "template", "spec"):
        node = _only(node, {key}, "patch")[key]
    containers = _only(node, {"containers"}, "pod spec")["containers"]
    if not isinstance(containers, list) or len(containers) != 1:
        raise ActionError("patch: exactly one container, the one at fault")
    for c in containers:
        _only(c, {"name", "securityContext", "resources", *_PROBES}, "container")
        if not _NAME_RE.fullmatch(str(c.get("name") or "")):
            raise ActionError("patch: every container needs its name")
        if len(c) == 1:
            raise ActionError("patch: container entry changes nothing")
        if "securityContext" in c:
            _check_security_context(c["securityContext"])
        if "resources" in c:
            for bag in _only(c["resources"], {"requests", "limits"}, "resources").values():
                _check_resources(_only(bag, _RES_KEY, "resources"))
        for probe in _PROBES & set(c):
            timings = _only(c[probe], _PROBE_TIMINGS, probe)
            if not all(_is_int(v, k != "initialDelaySeconds", 3600) for k, v in timings.items()):
                raise ActionError(f"patch: {probe} timings must be integers in 1..3600 "
                                  "(initialDelaySeconds may be 0)")
            if probe != "readinessProbe" and timings.get("successThreshold", 1) != 1:
                raise ActionError(f"patch: {probe}.successThreshold must be 1")


def _check_security_context(sc: Any) -> None:
    _only(sc, {*_HARDEN_ONLY, "capabilities", "runAsUser"}, "securityContext")
    for key, required in _HARDEN_ONLY.items():
        if key in sc and sc[key] is not required:
            raise ActionError(f"patch: securityContext.{key} may only be set to {required}")
    if "runAsUser" in sc and not _is_int(sc["runAsUser"], 1, 2**31 - 1):
        raise ActionError("patch: securityContext.runAsUser must be a non-root uid")
    if "capabilities" in sc:
        drop = _only(sc["capabilities"], {"drop"}, "capabilities")["drop"]
        if drop != ["ALL"]:  # the list is replaced, so a shorter one could loosen
            raise ActionError('patch: capabilities.drop may only be ["ALL"]')


# ── command-string safety ─────────────────────────────────────────────────────
def safe_kubectl_argv(command: str) -> list[str]:
    """Vet a ``commands:`` string and return it as a kubectl argv.

    Execution is argv-only (``shell=False`` in :mod:`cluster`), so shell metacharacters are
    inert data. On top of that: only ``-n`` may precede the sub-verb, flags
    that switch identity, cluster or input source are refused, Secret *values* cannot be
    printed, and a mutating command must name its namespace and be one of the five structured
    operations on an allowlisted kind. Raises :class:`UnsafeCommand` otherwise.
    """
    try:
        argv = shlex.split(command)
    except ValueError as exc:  # unbalanced quotes etc.
        raise UnsafeCommand(f"could not parse command {command!r}: {exc}") from exc
    if not argv or argv[0] != "kubectl":
        raise UnsafeCommand(f"not a kubectl command: {command!r}")
    verb, rest = _split_verb(argv[1:], command)
    if verb in _FORBIDDEN_VERBS:
        raise UnsafeCommand(f"forbidden kubectl verb '{verb}': {command!r}")
    if verb not in _ALLOWED_VERBS:
        raise UnsafeCommand(f"kubectl verb '{verb}' is not allowlisted: {command!r}")
    for tok in rest:
        flag = tok.split("=", 1)[0]
        glued = not tok.startswith("--") and tok[:2] in {"-f", "-k", "-s", "-w"}
        if flag in _FORBIDDEN_FLAGS or glued:
            raise UnsafeCommand(f"flag '{flag}' is not allowed: {command!r}")
    if verb in _READONLY_VERBS:
        if any("secret" in t.lower() for t in rest) and any(
                t.startswith(("-o", "--output", "--template")) for t in rest):
            raise UnsafeCommand(f"refusing to print Secret contents: {command!r}")
        return argv
    if _is_mutation(verb, rest):
        _as_action(verb, rest, _leading_namespace(argv[1:]), command)
    return argv


def mutation(command: str) -> Action | None:
    """The :class:`Action` a vetted command string amounts to, or None if it is read-only."""
    argv = safe_kubectl_argv(command)
    verb, rest = _split_verb(argv[1:], command)
    if not _is_mutation(verb, rest):
        return None
    return _as_action(verb, rest, _leading_namespace(argv[1:]), command)


def _leading_namespace(tokens: list[str]) -> str:
    """The namespace given before the verb (only namespace flags are allowed there)."""
    namespace = ""
    while tokens and tokens[0].startswith("-"):
        _, eq, value = tokens[0].partition("=")
        namespace = value if eq else tokens[1]
        tokens = tokens[1 if eq else 2:]
    return namespace


def _split_verb(tokens: list[str], command: str) -> tuple[str, list[str]]:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok.startswith("-"):
            return tok, tokens[i + 1:]
        if tok in _LEADING_FLAGS:
            i += 2
        elif tok.split("=", 1)[0] in _LEADING_FLAGS:
            i += 1
        else:
            raise UnsafeCommand(f"flag '{tok}' is not allowed before the verb: {command!r}")
    raise UnsafeCommand(f"no kubectl verb in {command!r}")


def _is_mutation(verb: str, rest: list[str]) -> bool:
    if verb == "rollout" and rest and rest[0] in _READONLY_ROLLOUT:
        return False
    return verb in _MUTATING_VERBS


def _as_action(verb: str, rest: list[str], namespace: str, command: str) -> Action:
    """Rebuild a mutating string as an :class:`Action`; refuse whatever does not fit."""
    if verb in ("set", "rollout"):
        name = {("set", "resources"): "set_resources", ("rollout", "restart"): "rollout_restart",
                ("rollout", "undo"): "rollout_undo"}.get((verb, rest[0] if rest else ""))
        if not name:
            raise UnsafeCommand(f"'{verb} {rest[0] if rest else ''}' is not allowed: {command!r}")
        rest = rest[1:]
    else:
        name = verb
    opts = {"-c": "container", "--containers": "container", "--requests": "requests",
            "--limits": "limits", "--replicas": "replicas", "--to-revision": "to_revision",
            "-p": "patch", "--patch": "patch", "--type": "type", "-n": "namespace",
            "--namespace": "namespace"}
    params: dict[str, Any] = {}
    words: list[str] = []
    it = iter(rest)
    for tok in it:
        if not tok.startswith("-"):
            words.append(tok)
            continue
        flag, eq, value = tok.partition("=")
        if flag not in opts:
            raise UnsafeCommand(f"flag '{flag}' is not allowed on '{name}': {command!r}")
        params[opts[flag]] = value if eq else next(it, "")
    if len(words) == 1 and "/" in words[0]:
        words = words[0].split("/", 1)
    if len(words) != 2:
        raise UnsafeCommand(f"expected exactly one kind/name target: {command!r}")
    if params.pop("type", "strategic") != "strategic":
        raise UnsafeCommand(f"only strategic-merge patches are allowed: {command!r}")
    namespace = params.pop("namespace", namespace)
    if not namespace:  # it would land wherever the kubeconfig happens to point
        raise UnsafeCommand(f"a command that changes something must name its namespace: {command!r}")
    action = Action(name, _KIND_ALIASES.get(words[0].lower(), words[0]), words[1], namespace,
                    params)
    try:
        action.validate()
    except ActionError as exc:
        raise UnsafeCommand(f"{exc}: {command!r}") from exc
    return action


def is_mutating(command: str) -> bool:
    """True if a (already vetted) kubectl command string changes cluster state."""
    try:
        verb, rest = _split_verb(shlex.split(command)[1:], command)
    except ValueError:  # UnsafeCommand is a ValueError
        return True
    return _is_mutation(verb, rest)


def commands_safety(commands: list[str]) -> tuple[bool, list[str]]:
    """Vet a list of command strings. Returns (all_safe, reasons_if_not)."""
    problems: list[str] = []
    for c in commands:
        try:
            safe_kubectl_argv(c)
        except UnsafeCommand as exc:
            problems.append(str(exc))
    return (not problems), problems


# ── helpers ───────────────────────────────────────────────────────────────────
def parse_kv(value: Any) -> dict[str, str]:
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
