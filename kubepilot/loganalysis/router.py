"""Routes an opaque crash to a log-RCA provider — or to nobody.

Selection precedence (cheap, stdlib-only, safe to call from `kubepilot config`):

1. ``KUBEPILOT_LOG_PROVIDER`` env — ``openai`` | ``ollama`` | ``remote`` | ``off``/``none``.
2. ``openai`` (BYO key, any OpenAI-compatible endpoint) when an LLM base-url + model + key
   are configured.
3. ``ollama`` when ``KUBEPILOT_OLLAMA_HOST`` is set.
4. otherwise ``off`` — the deterministic engine is the default; tier-two is opt-in, so there
   is no hosted endpoint reached unless you ask for one.

``analyze`` lazily imports the chosen provider (which pulls in pydantic via the
``[llm]`` extra) and is **defensive by construction**: a missing extra, an unreachable
endpoint, or invalid model output all degrade to ``None`` so the deterministic plan is
never blocked by the tier-two brain.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from .scrub import scrub_value

if TYPE_CHECKING:  # avoid importing pydantic-backed schema at module load
    from .schema import LogDiagnosis

_OFF = {"off", "none", "disabled", "0", "false"}


def provider_name(llm_configured: bool = False) -> str:
    """Resolve the active provider id without importing it (no pydantic needed).

    ``llm_configured`` is the caller's verdict (from config) that a BYO-key OpenAI-compatible
    endpoint is fully set up (base-url + model + key)."""
    env = (os.environ.get("KUBEPILOT_LOG_PROVIDER") or "").strip().lower()
    if env in _OFF:
        return "off"
    if env in ("openai", "remote", "ollama"):
        return env
    if os.environ.get("KUBEPILOT_OLLAMA_HOST"):
        return "ollama"
    if llm_configured:
        return "openai"
    return "off"


class LogRCARouter:
    """Picks and drives the tier-two provider for a single incident."""

    def __init__(self, api_url: str = "", api_key: str = "", tenant: str = "default", *,
                 llm_base_url: str = "", llm_model: str = "", llm_key: str = "") -> None:
        self.api_url = api_url
        self.api_key = api_key
        self.tenant = tenant
        self.llm_base_url = llm_base_url
        self.llm_model = llm_model
        self.llm_key = llm_key

    def _llm_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_model and self.llm_key)

    def name(self) -> str:
        return provider_name(self._llm_configured())

    def _provider(self):  # -> LogAnalyzer | None ; imports pydantic-backed code lazily
        name = self.name()
        if name == "off":
            return None
        if name == "openai":
            from .openai_provider import OpenAICompatProvider
            base = self.llm_base_url or os.environ.get("KUBEPILOT_LLM_BASE_URL", "")
            model = self.llm_model or os.environ.get("KUBEPILOT_LLM_MODEL", "")
            key = self.llm_key or os.environ.get("KUBEPILOT_LLM_KEY", "")
            if not (base and model and key):
                return None  # explicitly requested but incomplete — degrade, don't guess
            return OpenAICompatProvider(base, api_key=key, model=model)
        if name == "ollama":
            from .ollama import OllamaLocalProvider
            host = os.environ.get("KUBEPILOT_OLLAMA_HOST", "http://localhost:11434")
            model = os.environ.get("KUBEPILOT_OLLAMA_MODEL", "qwen2.5-coder:1.5b")
            return OllamaLocalProvider(host, model=model)
        from .remote import RemoteSLMProvider
        url = os.environ.get("KUBEPILOT_CLOUD_URL") or self.api_url
        if not url:
            return None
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
            # Scrub here as well as at the call site: this is the one door every provider
            # sits behind, so no caller can forget. Scrubbing twice is harmless. The lines are
            # joined first, because a private key spans several of them.
            lines = scrub_value("\n".join(logs)).split("\n")
            return provider.analyze(lines, scrub_value(incident))
        except Exception:
            return None  # transport / validation / model failure — never block the loop
