"""Routes an opaque crash to a log-RCA provider — or to nobody.

Selection precedence (cheap, stdlib-only, safe to call from `kubepilot config`):

1. ``KUBEPILOT_LOG_PROVIDER`` env — ``remote`` | ``ollama`` | ``off``/``none``.
2. ``ollama`` is implied when ``KUBEPILOT_OLLAMA_HOST`` is set.
3. otherwise ``remote`` (the zero-friction hosted default).

``analyze`` lazily imports the chosen provider (which pulls in pydantic via the
``[llm]`` extra) and is **defensive by construction**: a missing extra, an unreachable
endpoint, or invalid model output all degrade to ``None`` so the deterministic plan is
never blocked by the tier-two brain.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # avoid importing pydantic-backed schema at module load
    from .schema import LogDiagnosis

_OFF = {"off", "none", "disabled", "0", "false"}


def provider_name(api_url: str = "") -> str:
    """Resolve the active provider id without importing it (no pydantic needed)."""
    env = (os.environ.get("KUBEPILOT_LOG_PROVIDER") or "").strip().lower()
    if env in _OFF:
        return "off"
    if env in ("remote", "ollama"):
        return env
    if os.environ.get("KUBEPILOT_OLLAMA_HOST"):
        return "ollama"
    return "remote"


class LogRCARouter:
    """Picks and drives the tier-two provider for a single incident."""

    def __init__(self, api_url: str = "", api_key: str = "", tenant: str = "default") -> None:
        self.api_url = api_url
        self.api_key = api_key
        self.tenant = tenant

    def name(self) -> str:
        return provider_name(self.api_url)

    def _provider(self):  # -> LogAnalyzer | None ; imports pydantic-backed code lazily
        name = self.name()
        if name == "off":
            return None
        if name == "ollama":
            from .ollama import OllamaLocalProvider
            host = os.environ.get("KUBEPILOT_OLLAMA_HOST", "http://localhost:11434")
            model = os.environ.get("KUBEPILOT_OLLAMA_MODEL", "qwen2.5-coder:1.5b")
            return OllamaLocalProvider(host, model=model)
        from .remote import DEFAULT_CLOUD_URL, RemoteSLMProvider
        # A self-hosted control plane (api_url) takes precedence over the cloud default.
        url = self.api_url or os.environ.get("KUBEPILOT_CLOUD_URL", DEFAULT_CLOUD_URL)
        return RemoteSLMProvider(url, api_key=self.api_key, tenant=self.tenant)

    def analyze(self, logs: list[str], incident: dict[str, Any]) -> "LogDiagnosis | None":
        """Best-effort structured diagnosis. Returns ``None`` on any failure."""
        if not logs:
            return None
        try:
            provider = self._provider()
        except ModuleNotFoundError:
            return None  # [llm] extra not installed — silently skip tier-two
        if provider is None:
            return None
        try:
            return provider.analyze(logs, incident)
        except Exception:
            return None  # transport / validation / model failure — never block the loop
