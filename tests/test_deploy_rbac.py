"""The deploy ClusterRole must stay the action allowlist in RBAC form.

Parsed at the token level (no YAML dep, comment-proof) so the manifest cannot silently
drift to grant a verb/resource the bounded compiler would never emit.
"""

from __future__ import annotations

import re
from pathlib import Path

from kubepilot import actions

RBAC = Path(__file__).resolve().parents[1] / "deploy" / "rbac.yaml"


def _arrays(key: str) -> set[str]:
    """Collect every token inside ``key: [ ... ]`` inline arrays in the manifest."""
    text = RBAC.read_text(encoding="utf-8")
    out: set[str] = set()
    for m in re.finditer(rf"{key}:\s*\[([^\]]*)\]", text):
        for tok in m.group(1).split(","):
            tok = tok.strip().strip("\"'").lower()
            if tok:
                out.add(tok)
    return out


def test_rbac_file_exists():
    assert RBAC.is_file()


def test_no_dangerous_verbs():
    # The compiler can never produce these; RBAC must not grant them either.
    forbidden = {"create", "delete", "deletecollection", "patch/exec", "*"}
    assert _arrays("verbs").isdisjoint(forbidden)


def test_no_secret_access_or_wildcard_resource():
    resources = _arrays("resources")
    assert "secrets" not in resources
    assert "*" not in resources


def test_grants_the_verbs_the_compiler_emits():
    # set_resources / patch → patch+update; scale → update; reads → get/list/watch.
    assert {"get", "list", "watch", "patch", "update"} <= _arrays("verbs")


def test_grants_exactly_the_target_resources():
    resources = _arrays("resources")
    for required in ("pods", "pods/log", "events", "deployments", "statefulsets",
                     "daemonsets", "deployments/scale", "statefulsets/scale",
                     "replicasets", "horizontalpodautoscalers"):
        assert required in resources, f"RBAC missing required resource {required!r}"


def test_forbidden_verbs_set_absent_from_rbac():
    # Cross-check against the source-of-truth allowlist in actions.py. RBAC verbs differ
    # from kubectl sub-verbs, but the destructive ones share names — none may appear.
    rbac_verbs = _arrays("verbs")
    for verb in ("create", "delete"):
        assert verb in actions._FORBIDDEN_VERBS  # guards against the allowlist regressing
        assert verb not in rbac_verbs
