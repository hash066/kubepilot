"""Tier-two log analysis: an optional model that explains application crashes.

Faults whose cause is in the pod status (OOMKilled, ImagePullBackOff, a missing Secret, …)
are handled by detectors and skills, without a model. This package is for the rest: crashes
whose reason lives in the logs.

Design:

* :class:`~kubepilot.loganalysis.base.LogAnalyzer` — the pluggable interface.
* :class:`~kubepilot.loganalysis.openai_provider.OpenAICompatProvider` — opt-in, BYO key:
  any OpenAI-compatible endpoint (Nebius AI Studio / OpenAI / Together / local vLLM).
* :class:`~kubepilot.loganalysis.ollama.OllamaLocalProvider` — air-gapped: a local
  Ollama model, nothing leaves the machine.
* :class:`~kubepilot.loganalysis.remote.RemoteSLMProvider` — a keyless proxy that you host.
* :func:`~kubepilot.loganalysis.scrub.prepare_logs` — caps + de-noises + scrubs PII
  *before* anything is sent anywhere.
* :class:`~kubepilot.loganalysis.router.LogRCARouter` — picks the provider.

Everything that touches a model returns a strict, pydantic-validated
:class:`~kubepilot.loganalysis.schema.LogDiagnosis`. pydantic ships in the optional
``[llm]`` extra; :mod:`kubepilot.loganalysis.scrub` and provider *selection* stay
stdlib-only so the core CLI never imports it.
"""

from __future__ import annotations

__all__ = ["scrub", "router"]
