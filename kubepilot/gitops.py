"""The hybrid write model's PR path: turn a structured fix into a GitHub pull request.

KubePilot auto-applies *low-risk* structured actions directly (see :mod:`remediator`).
Everything else used to wait in a terminal queue. With GitOps configured, a medium/high-risk
fix instead becomes a **pull request** carrying a declarative patch — a human merges it and
Argo/Flux reconciles the change. The cluster credential is never used for these; the only
power exercised is opening a PR against one repo.

Design constraints (preserve the moat):
* **Stdlib only** — GitHub is reached with :mod:`urllib.request`, exactly like
  :mod:`kubepilot.loganalysis.remote`. No PyGithub, no `git`/`gh` binaries in the image.
* **Declarative verbs only** — ``set_resources`` / ``patch`` / ``scale`` map cleanly to a
  desired-state patch. Imperative verbs (``rollout_restart`` / ``rollout_undo``) are *not*
  a file change, so :func:`render_patch` returns ``None`` and the caller keeps them in the
  approval queue.
* **Defensive by construction** — every network failure degrades to ``None`` so the loop
  falls back to the queue and healing is never blocked by the PR path.
"""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# propose_fix outcomes (the caller maps these to status + messaging).
OPENED = "opened"        # a real PR was created
SIM = "sim"              # --sim: narrated, no network touched
INELIGIBLE = "ineligible"  # action cannot be expressed as a desired-state patch
ERROR = "error"          # GitOps configured but the API call failed → fall back to queue

_API = "https://api.github.com"

# Workload kind → the apiVersion a GitOps patch manifest must carry.
_API_VERSION = {
    "Deployment": "apps/v1",
    "StatefulSet": "apps/v1",
    "DaemonSet": "apps/v1",
    "ReplicaSet": "apps/v1",
    "HorizontalPodAutoscaler": "autoscaling/v2",
}


# ── patch rendering ────────────────────────────────────────────────────────────
def render_patch(action_spec: dict[str, Any], path_template: str) -> tuple[str, str] | None:
    """Render a structured action as a ``(repo_path, file_text)`` strategic-merge patch.

    Returns ``None`` when the action is imperative (no desired-state representation) or
    lacks the detail needed to write a precise patch (e.g. ``set_resources`` with no
    container name). The text is pretty JSON — a valid YAML subset Argo/Flux/kustomize
    accept, so we need no YAML emitter and no third-party dependency.
    """
    kind = action_spec.get("target", "")
    workload = action_spec.get("workload", "")
    namespace = action_spec.get("namespace", "")
    api_version = _API_VERSION.get(kind)
    if not api_version or not workload or not namespace:
        return None
    fragment = _spec_fragment(action_spec)
    if fragment is None:
        return None

    doc: dict[str, Any] = {
        "apiVersion": api_version,
        "kind": kind,
        "metadata": {"name": workload, "namespace": namespace},
    }
    _deep_merge(doc, fragment)
    path = path_template.format(namespace=namespace, workload=workload, kind=kind.lower())
    return path, json.dumps(doc, indent=2) + "\n"


def _spec_fragment(action_spec: dict[str, Any]) -> dict[str, Any] | None:
    """The partial-manifest body for a verb, or ``None`` if it has no declarative form."""
    verb = action_spec.get("verb", "")
    params = action_spec.get("params", {}) or {}

    if verb == "patch":
        patch = params.get("patch")
        if isinstance(patch, str):
            try:
                patch = json.loads(patch)
            except ValueError:
                return None
        return patch if isinstance(patch, dict) and patch else None

    if verb == "scale":
        rep = params.get("replicas")
        if rep is None or not str(rep).isdigit():
            return None
        return {"spec": {"replicas": int(rep)}}

    if verb == "set_resources":
        container = params.get("container")
        if not container:
            return None  # a strategic merge keys containers by name — we must know it
        resources: dict[str, Any] = {}
        reqs = _kv(params.get("requests"))
        lims = _kv(params.get("limits"))
        if reqs:
            resources["requests"] = reqs
        if lims:
            resources["limits"] = lims
        if not resources:
            return None
        return {"spec": {"template": {"spec": {"containers": [
            {"name": container, "resources": resources}]}}}}

    # rollout_restart / rollout_undo / anything else: imperative, not a desired-state edit.
    return None


# ── GitHub REST (urllib, stdlib only) ──────────────────────────────────────────
def open_pr(
    repo: str, base: str, branch: str, files: dict[str, str],
    title: str, body: str, token: str, *, timeout: int = 20,
) -> str | None:
    """Create ``branch`` off ``base``, commit ``files``, and open a PR. URL or ``None``.

    ``repo`` is ``owner/name``. Any HTTP/transport error returns ``None`` so the caller
    degrades to the approval queue rather than failing the remediation loop.
    """
    try:
        existing_pr = _open_pull(repo, base, branch, token, timeout)
        if existing_pr:
            return existing_pr
        ref = _request("GET", f"{_API}/repos/{repo}/git/ref/heads/{base}", token, timeout=timeout)
        base_sha = ((ref or {}).get("object") or {}).get("sha")
        if not base_sha:
            return None
        try:
            _request("POST", f"{_API}/repos/{repo}/git/refs", token, timeout=timeout,
                     data={"ref": f"refs/heads/{branch}", "sha": base_sha})
        except urllib.error.HTTPError as exc:
            if exc.code != 422:  # 422 = the branch is left over from an interrupted attempt
                raise
        for path, content in files.items():
            payload: dict[str, Any] = {
                "message": title,
                "content": base64.b64encode(content.encode()).decode(),
                "branch": branch,
            }
            existing = _file_sha(repo, path, branch, token, timeout)
            if existing:
                payload["sha"] = existing
            _request("PUT", f"{_API}/repos/{repo}/contents/{path}", token,
                     timeout=timeout, data=payload)
        pr = _request("POST", f"{_API}/repos/{repo}/pulls", token, timeout=timeout,
                      data={"title": title, "head": branch, "base": base, "body": body})
        return (pr or {}).get("html_url")
    except (urllib.error.URLError, ValueError, KeyError, OSError):
        return None


def propose_fix(
    cfg: Any, incident: dict[str, Any], plan: dict[str, Any], *, sim: bool,
) -> tuple[str, str]:
    """Try to express ``plan`` as a PR. Returns ``(outcome, detail)``.

    ``outcome`` is one of OPENED / SIM / INELIGIBLE / ERROR; ``detail`` is the PR URL, a
    narration line (sim), or a human reason. The caller owns status + audit.
    """
    action_spec = plan.get("action_spec")
    if not action_spec:
        return INELIGIBLE, "no structured action — cannot express as a GitOps patch"
    rendered = render_patch(action_spec, cfg.git_manifest_path)
    if rendered is None:
        verb = action_spec.get("verb", "?")
        return INELIGIBLE, f"'{verb}' is imperative — apply via the approval queue"
    path, text = rendered
    # Same fix, same branch: a retry finds the pull request that is already open.
    digest = hashlib.sha256(f"{path}\n{text}".encode()).hexdigest()[:8]
    branch = f"kubepilot/{incident.get('id', 'fix')}-{digest}"
    title = (f"kubepilot: {plan.get('action', 'remediation')} for "
             f"{incident.get('namespace')}/{incident.get('name')}")
    if sim:
        repo = cfg.git_repo or "(configure git_repo)"
        return SIM, f"would open PR on {repo} ({branch}) → {path}"
    if not (cfg.git_repo and cfg.github_token):
        return ERROR, "GitOps not configured (set git_repo + GITHUB_TOKEN) — left for approval"
    url = open_pr(cfg.git_repo, cfg.git_base_branch, branch, {path: text},
                  title, _pr_body(incident, plan, path), cfg.github_token)
    if url:
        return OPENED, url
    return ERROR, "GitHub PR API call failed — left for terminal approval"


def _pr_body(incident: dict[str, Any], plan: dict[str, Any], path: str) -> str:
    lines = [
        f"**KubePilot** proposes this fix for incident `{incident.get('id')}`.",
        "",
        f"- **Workload:** `{incident.get('namespace')}/{incident.get('name')}`",
        f"- **Reason:** {incident.get('reason')}  ·  **risk:** {plan.get('risk')}",
        f"- **Root cause:** {plan.get('root_cause', '')}",
        f"- **Action:** {plan.get('action', '')} — {plan.get('summary', '')}",
        f"- **Patch file:** `{path}`",
        "",
        "Merging this lets your GitOps controller (Argo/Flux) reconcile the change. "
        "KubePilot did **not** touch the cluster directly for this medium/high-risk fix.",
    ]
    if plan.get("verify"):
        lines += ["", "**Verify after merge:**", "```", *plan["verify"], "```"]
    return "\n".join(lines)


def _open_pull(repo: str, base: str, branch: str, token: str, timeout: int) -> str | None:
    """URL of the open pull request from ``branch`` into ``base``, if there is one."""
    head = urllib.parse.quote(f"{repo.split('/')[0]}:{branch}")
    query = f"state=open&head={head}&base={urllib.parse.quote(base, safe='')}"
    pulls = _request("GET", f"{_API}/repos/{repo}/pulls?{query}", token, timeout=timeout)
    return pulls[0].get("html_url") if isinstance(pulls, list) and pulls else None


def _file_sha(repo: str, path: str, branch: str, token: str, timeout: int) -> str | None:
    """Existing blob sha for ``path`` on ``branch`` (needed to update), else ``None``."""
    try:
        meta = _request("GET", f"{_API}/repos/{repo}/contents/{path}?ref={branch}",
                        token, timeout=timeout)
    except (urllib.error.URLError, ValueError, OSError):
        return None
    return (meta or {}).get("sha") if isinstance(meta, dict) else None


def _request(
    method: str, url: str, token: str, *, data: dict[str, Any] | None = None, timeout: int = 20,
) -> dict[str, Any]:
    """One GitHub REST call → parsed JSON dict. Raises on transport/HTTP error."""
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "kubepilot",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (https only)
        raw = resp.read().decode()
    return json.loads(raw) if raw else {}


# ── helpers ─────────────────────────────────────────────────────────────────────
def _kv(value: Any) -> dict[str, str]:
    """Accept ['memory=192Mi','cpu=250m'] or 'memory=192Mi,cpu=250m' → dict."""
    if not value:
        return {}
    items = value if isinstance(value, list) else str(value).split(",")
    out: dict[str, str] = {}
    for item in items:
        s = str(item).strip()
        if "=" in s:
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _deep_merge(dst: dict[str, Any], src: dict[str, Any]) -> None:
    """Recursively merge ``src`` into ``dst`` (dict values merged, others overwritten)."""
    for key, val in src.items():
        if isinstance(val, dict) and isinstance(dst.get(key), dict):
            _deep_merge(dst[key], val)
        else:
            dst[key] = val
