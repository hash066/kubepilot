"""Tier-two log-RCA — the *only* place KubePilot ever spends a language model.

Deterministic detectors + the skills engine resolve the ~90% of incidents whose
cause is structured (OOMKilled, ImagePullBackOff, CreateContainerConfigError, …)
at zero token cost. This package is the fallback brain for the unstructured
remainder: opaque application crashes whose reason lives in the logs, not the pod
status object.

Design:

* :class:`~kubepilot.loganalysis.base.LogAnalyzer` — the pluggable interface.
* :class:`~kubepilot.loganalysis.openai_provider.OpenAICompatProvider` — opt-in, BYO key:
  any OpenAI-compatible endpoint (Nebius AI Studio / OpenAI / Together / local vLLM).
* :class:`~kubepilot.loganalysis.ollama.OllamaLocalProvider` — air-gapped: a local
  Ollama model, nothing leaves the machine.
* :class:`~kubepilot.loganalysis.remote.RemoteSLMProvider` — a future keyless hosted proxy
  (explicit opt-in; not the default — the deterministic engine is).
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
