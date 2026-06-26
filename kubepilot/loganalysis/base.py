"""The pluggable log-analyzer interface.

A provider takes already-scrubbed log lines plus light incident context and returns a
validated :class:`LogDiagnosis`. Providers must be side-effect-free beyond their one
network/inference call and must never raise on bad model output — they validate through
:class:`LogDiagnosis` and let the router decide what to do with a failure.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .schema import LogDiagnosis


class LogAnalyzer(ABC):
    """Base class for every tier-two log-RCA provider."""

    #: short, stable identifier surfaced in `kubepilot config` and the audit trail.
    name: str = "base"

    @abstractmethod
    def analyze(self, logs: list[str], incident: dict[str, Any]) -> LogDiagnosis:
        """Return a structured diagnosis for these scrubbed log lines.

        ``incident`` is a light dict (namespace/name/reason/container) for prompt
        grounding — never the full pod spec. Implementations should raise on a
        transport/validation failure; the router catches and degrades gracefully.
        """
        raise NotImplementedError
