"""Configuration + state directory resolution.

Config precedence (low -> high): defaults < ~/.kubepilot/config.toml < env vars.
Everything is optional: with no config KubePilot runs fully offline against the
deterministic skills engine.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


def home_dir() -> Path:
    override = os.environ.get("KUBEPILOT_HOME")
    base = Path(override) if override else Path.home() / ".kubepilot"
    base.mkdir(parents=True, exist_ok=True)
    return base


def skills_dir() -> Path:
    """Resolve the skills library directory.

    1. ``KUBEPILOT_SKILLS_DIR`` env override
    2. the repo-root ``skills/`` folder (monorepo layout)
    3. ``~/.kubepilot/skills``
    """
    env = os.environ.get("KUBEPILOT_SKILLS_DIR")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    # standalone repo: kubepilot/skills/ lives at parents[1]
    # monorepo: skills/ lives at parents[2] (E:/Forge/skills/)
    for depth in (1, 2):
        candidate = here.parents[depth] / "skills"
        if candidate.is_dir():
            return candidate
    # Packaged wheel: skills are force-included alongside the package.
    bundled = here.parent / "_skills"
    if bundled.is_dir():
        return bundled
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
            except Exception:
                pass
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
