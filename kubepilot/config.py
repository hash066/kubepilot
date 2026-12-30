"""Configuration + state directory resolution.

Config precedence (low -> high): defaults < ~/.kubepilot/config.toml < env vars.
Everything is optional: with no config KubePilot runs fully offline against the
deterministic skills engine.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


def home_dir() -> Path:
    override = os.environ.get("KUBEPILOT_HOME")
    base = Path(override) if override else Path.home() / ".kubepilot"
    base.mkdir(parents=True, exist_ok=True)
    return base


if os.name == "nt":  # pragma: no cover - exercised on Windows only
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Serialise writers of ``path`` (in-cluster, the loop and an exec'd `fix` overlap).

    An operating-system lock: it is released when its owner dies, however it dies, and it can
    never be taken from an owner that is merely slow."""
    if _read_only:  # nothing will be written
        yield
        return
    fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while not _try_lock(fd):
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


_scope = ""
_simulated = False
_read_only = False


def set_scope(scope: str, *, simulated: bool = False) -> None:
    """Choose whose incidents this run works on: a kubeconfig context, or the simulator."""
    global _scope, _simulated
    _scope, _simulated = scope, simulated


def scope() -> str:
    return _scope


def simulated() -> bool:
    return _simulated


def set_read_only(value: bool) -> None:
    """A dry run decides everything and stores nothing, not even its own incident list."""
    global _read_only
    _read_only = value


def read_only() -> bool:
    return _read_only


def scope_dir() -> Path:
    """Per-cluster state, so staging, production and the simulator never mix.

    The hash keeps apart contexts that look alike once made filename-safe (`a/b` and `a:b`),
    and a context that happens to be called `sim`."""
    if _simulated:
        name = "sim"
    else:
        readable = re.sub(r"[^A-Za-z0-9_.\-]", "_", _scope).lstrip(".")[:60] or "default"
        name = f"{readable}-{hashlib.sha256(_scope.encode()).hexdigest()[:8]}"
    path = home_dir() / "clusters" / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def skills_dir() -> Path:
    """Resolve the skills library directory.

    1. ``KUBEPILOT_SKILLS_DIR`` env override
    2. the library bundled with an installed package
    3. the repo's ``skills/`` folder, when running from a checkout
    """
    env = os.environ.get("KUBEPILOT_SKILLS_DIR")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    # Bundled first: in an installed package the checkout path would be
    # `site-packages/skills`, which any other distribution could provide.
    for candidate in (here.parent / "_skills", here.parents[1] / "skills"):
        if candidate.is_dir():
            return candidate
    return home_dir() / "skills"


@dataclass
class Config:
    api_url: str = ""
    api_key: str = ""
    tenant_id: str = "default"
    model: str = ""
    use_llm: bool = False
    # GitOps (hybrid write model): medium/high-risk fixes become a PR against this repo
    # instead of a direct cluster mutation. Empty repo or absent token → feature off.
    git_repo: str = ""            # "owner/name"
    git_base_branch: str = "main"
    git_manifest_path: str = "clusters/{namespace}/{workload}.patch.json"
    github_token: str = ""        # never persisted to config.toml — env only
    # Tier-two log RCA (opt-in, BYO key): any OpenAI-compatible endpoint (Nebius/OpenAI/…).
    # All three must be set for the `openai` provider to engage; otherwise tier-two is off.
    llm_base_url: str = ""        # e.g. https://api.studio.nebius.ai/v1
    llm_model: str = ""           # e.g. Qwen/Qwen2.5-Coder-7B-Instruct
    llm_key: str = ""             # secret — env only, never persisted to config.toml
    # Fleet uplink (open-core → SaaS): when a cluster_id *and* api_url are set, KubePilot
    # reports cluster snapshots (and LLM-path remediations) to the control plane so a
    # multi-cluster dashboard can aggregate them. Off by default — the core stays local.
    cluster_id: str = ""          # this cluster's fleet name, e.g. "prod-eu-1"
    # Integrations (integration-first): expose Prometheus metrics + fire event webhooks so
    # KubePilot shows up in the tools you already run. All off (0 / empty) by default.
    metrics_port: int = 0         # >0 serves /metrics on the running loop
    slack_webhook: str = ""       # Slack incoming-webhook URL (secret — env only)
    webhook_url: str = ""         # generic event webhook URL (secret — env only)

    @classmethod
    def load(cls) -> "Config":
        cfg = cls()
        toml_path = home_dir() / "config.toml"
        if toml_path.is_file():
            try:
                data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
                cfg.api_url = str(data.get("api_url", cfg.api_url))
                cfg.api_key = str(data.get("api_key", cfg.api_key))
                cfg.tenant_id = str(data.get("tenant_id", cfg.tenant_id))
                cfg.model = str(data.get("model", cfg.model))
                cfg.use_llm = bool(data.get("use_llm", cfg.use_llm))
                cfg.git_repo = str(data.get("git_repo", cfg.git_repo))
                cfg.git_base_branch = str(data.get("git_base_branch", cfg.git_base_branch))
                cfg.git_manifest_path = str(data.get("git_manifest_path", cfg.git_manifest_path))
                cfg.llm_base_url = str(data.get("llm_base_url", cfg.llm_base_url))
                cfg.llm_model = str(data.get("llm_model", cfg.llm_model))
                cfg.cluster_id = str(data.get("cluster_id", cfg.cluster_id))
                cfg.metrics_port = int(data.get("metrics_port", cfg.metrics_port))
            except (OSError, ValueError, TypeError, OverflowError) as exc:
                print(f"warning: {toml_path} is invalid, using defaults ({exc})", file=sys.stderr)
        cfg.api_url = os.environ.get("KUBEPILOT_API_URL", cfg.api_url)
        cfg.api_key = os.environ.get("KUBEPILOT_API_KEY", cfg.api_key)
        cfg.tenant_id = os.environ.get("KUBEPILOT_TENANT", cfg.tenant_id)
        cfg.model = os.environ.get("KUBEPILOT_MODEL", cfg.model)
        cfg.git_repo = os.environ.get("KUBEPILOT_GIT_REPO", cfg.git_repo)
        cfg.git_base_branch = os.environ.get("KUBEPILOT_GIT_BASE", cfg.git_base_branch)
        cfg.git_manifest_path = os.environ.get("KUBEPILOT_GIT_PATH", cfg.git_manifest_path)
        # The PR token is a secret: read it only from the environment (a mounted Secret
        # in-cluster), never from config.toml on disk.
        cfg.github_token = os.environ.get("GITHUB_TOKEN", cfg.github_token)
        cfg.llm_base_url = os.environ.get("KUBEPILOT_LLM_BASE_URL", cfg.llm_base_url)
        cfg.llm_model = os.environ.get("KUBEPILOT_LLM_MODEL", cfg.llm_model)
        cfg.llm_key = os.environ.get("KUBEPILOT_LLM_KEY", cfg.llm_key)  # secret — env only
        cfg.cluster_id = os.environ.get("KUBEPILOT_CLUSTER_ID", cfg.cluster_id)
        if os.environ.get("KUBEPILOT_METRICS_PORT"):
            try:
                cfg.metrics_port = int(os.environ["KUBEPILOT_METRICS_PORT"])
            except ValueError:
                pass
        cfg.slack_webhook = os.environ.get("KUBEPILOT_SLACK_WEBHOOK", cfg.slack_webhook)
        cfg.webhook_url = os.environ.get("KUBEPILOT_WEBHOOK_URL", cfg.webhook_url)
        if os.environ.get("KUBEPILOT_USE_LLM"):
            cfg.use_llm = os.environ["KUBEPILOT_USE_LLM"].lower() in ("1", "true", "yes")
        # Having an API URL configured implies the LLM path is desired.
        if cfg.api_url and not os.environ.get("KUBEPILOT_USE_LLM"):
            cfg.use_llm = True
        return cfg

    def redacted_key(self) -> str:
        return _redact(self.api_key)

    def redacted_token(self) -> str:
        return _redact(self.github_token)

    def redacted_llm_key(self) -> str:
        return _redact(self.llm_key)

    def gitops_enabled(self) -> bool:
        """PR-high path is live only when a repo *and* a token are both present."""
        return bool(self.git_repo and self.github_token)

    def llm_configured(self) -> bool:
        """The BYO-key OpenAI-compatible provider engages only when fully configured."""
        return bool(self.llm_base_url and self.llm_model and self.llm_key)

    def uplink_enabled(self) -> bool:
        """Fleet telemetry uplink is live only when a control plane *and* a cluster id
        are both set — so the open-core install never phones home by default."""
        return bool(self.api_url and self.cluster_id)

    def integrations(self) -> list[str]:
        """Active integration surfaces, for display (empty = fully local)."""
        active: list[str] = []
        if self.metrics_port:
            active.append(f"metrics::{self.metrics_port}")
        if self.slack_webhook:
            active.append("slack")
        if self.webhook_url:
            active.append("webhook")
        return active


def _redact(secret: str) -> str:
    if len(secret) > 8:
        return f"{secret[:4]}...{secret[-4:]}"
    return "****" if secret else "(unset)"
