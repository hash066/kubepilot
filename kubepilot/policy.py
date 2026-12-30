"""RemediationPolicy — the approve-only safety gate.

The product promise: *engineers only approve actions; KubePilot runs the loop.*
The policy decides, per plan, whether a fix may auto-apply or must wait for a
human. Default posture: **approve-only + auto-apply low-risk**.
"""

from __future__ import annotations

import json
import sys
import tomllib
from dataclasses import dataclass, field
from typing import Any

from . import actions, config
from .detectors import SYSTEM_NAMESPACES
from .models import Plan

_RISK_RANK = {"low": 1, "medium": 2, "high": 3}

# Never changed automatically, whatever the policy file says.
ALWAYS_PROTECTED = (*SYSTEM_NAMESPACES, "kubepilot-system")

AUTO = "auto"
APPROVE = "approve"


@dataclass
class RemediationPolicy:
    auto_remediate: bool = True
    # Highest risk class eligible for hands-off auto-remediation.
    auto_max_risk: str = "low"
    # Hard kill-switch: when True, nothing is ever applied automatically.
    require_approval_all: bool = False
    # Namespaces where a human always decides: the built-in ones plus yours.
    protected_namespaces: list[str] = field(default_factory=lambda: [*ALWAYS_PROTECTED])
    # Automatic memory increases stop here. A leak should reach a person, not the node.
    auto_max_memory: str = "4Gi"
    # Circuit breaker: automatic attempts per workload in 24h.
    auto_max_attempts: int = 3

    @classmethod
    def load(cls) -> "RemediationPolicy":
        """Read policy.toml. Fails *closed*: a file we cannot fully understand turns
        automation off, because the typo may well be in the line that was meant to."""
        path = config.home_dir() / "policy.toml"
        try:
            try:
                path.lstat()
            except FileNotFoundError:
                return cls()  # none was written; a dangling link or unreadable file fails below
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            pol = cls()
            for key, value in data.items():
                pol._assign(key, value)
            return pol
        except (OSError, ValueError) as exc:  # TOMLDecodeError is a ValueError
            print(f"warning: {path} is invalid ({exc}); nothing will be applied automatically.",
                  file=sys.stderr)
            return cls(auto_remediate=False, require_approval_all=True)

    def _assign(self, key: str, value: Any) -> None:
        if key in ("auto_remediate", "require_approval_all"):
            ok = isinstance(value, bool)
        elif key == "auto_max_risk":
            ok = isinstance(value, str) and value in _RISK_RANK
        elif key == "auto_max_memory":
            ok = isinstance(value, str) and actions.parse_memory(value) is not None
        elif key == "auto_max_attempts":
            ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        elif key == "protected_namespaces":
            ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
            if ok:  # the built-in ones cannot be unprotected by leaving them out
                value = list(dict.fromkeys([*ALWAYS_PROTECTED, *value]))
        else:
            raise ValueError(f"unknown policy key: {key}")
        if not ok:
            hint = " (one of: low, medium, high)" if key == "auto_max_risk" else ""
            raise ValueError(f"invalid value for {key}: {value!r}{hint}")
        setattr(self, key, value)

    def save(self) -> None:
        path = config.home_dir() / "policy.toml"
        # JSON scalars and string lists are valid TOML values.
        lines = [f"{k} = {json.dumps(v)}" for k, v in vars(self).items()]
        path.write_text("\n".join(["# KubePilot RemediationPolicy", *lines, ""]), encoding="utf-8")

    def evaluate(self, plan: Plan, attempts: int = 0) -> tuple[str, str]:
        """``(AUTO | APPROVE, why)`` for a plan already tried ``attempts`` times in 24h.

        The cardinal rule: **only a bounded, validated structured action
        (``plan.action_spec``) is ever eligible for auto-apply.** Command strings, manual
        runbooks, and LLM-authored fixes always route to a human, no matter what risk/auto
        they self-report — so a skill cannot smuggle a raw command into the auto path by
        setting ``auto: true``.
        """
        if self.require_approval_all or not self.auto_remediate:
            return APPROVE, "automatic fixes are switched off"
        if plan.unsafe:
            return APPROVE, "contains a command KubePilot will not run"
        if not plan.action_spec:        # ← only the compiler's output may auto-apply
            return APPROVE, plan.hold or "needs a human decision, no bounded fix exists"
        try:
            act = actions.Action.from_dict(plan.action_spec)
            act.validate()
        except actions.ActionError as exc:
            return APPROVE, f"action failed validation: {exc}"
        if plan.hold:
            return APPROVE, plan.hold
        if not plan.auto:
            return APPROVE, f"{plan.risk}-risk fix that is never automatic"
        if _RISK_RANK.get(plan.risk, 3) > _RISK_RANK.get(self.auto_max_risk, 0):
            return APPROVE, f"{plan.risk} risk is above the {self.auto_max_risk} threshold"
        if act.namespace in self.protected_namespaces:
            return APPROVE, f"namespace {act.namespace} is protected"
        ceiling = actions.parse_memory(self.auto_max_memory) or 0
        for memory in act.memory_values():
            if (actions.parse_memory(memory) or 0) > ceiling:
                return APPROVE, f"{memory} is above the {self.auto_max_memory} automatic ceiling"
        if attempts >= self.auto_max_attempts:
            return APPROVE, (f"already tried {attempts} times in 24h without lasting effect, "
                             "a person should look")
        return AUTO, "low-risk bounded fix"

    def decision(self, plan: Plan, attempts: int = 0) -> str:
        """Return AUTO if the plan may auto-apply, else APPROVE."""
        return self.evaluate(plan, attempts)[0]

    def set_kv(self, key: str, value: str) -> None:
        key, value = key.strip(), value.strip()
        parsed: Any = value
        if key in ("auto_remediate", "require_approval_all"):
            words = {"1": True, "true": True, "yes": True, "on": True,
                     "0": False, "false": False, "no": False, "off": False}
            parsed = words.get(value.lower(), value)
        elif key == "auto_max_attempts" and value.isdigit():
            parsed = int(value)
        elif key == "protected_namespaces":
            parsed = [v.strip() for v in value.split(",") if v.strip()]
        self._assign(key, parsed)
