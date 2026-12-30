"""The strict contract every log-RCA provider must satisfy.

A provider returns *exactly* these three fields — no more, no less. ``extra="forbid"``
means a hallucinated extra key is a hard validation error, not silently dropped, so a
misbehaving model or endpoint fails loudly instead of poisoning the remediation loop.

pydantic lives in the optional ``[llm]`` extra. Importing this module without it raises
a clear, actionable error rather than a bare ``ModuleNotFoundError``.
"""

from __future__ import annotations

try:
    from pydantic import BaseModel, ConfigDict, Field, field_validator
except ModuleNotFoundError as exc:  # pragma: no cover - exercised via the install path
    raise ModuleNotFoundError(
        "KubePilot log-RCA needs pydantic. Install the extra:  pip install 'kubepilot[llm]'"
    ) from exc


from ..models import clean_text


class LogDiagnosis(BaseModel):
    """A model's structured verdict on an opaque application crash."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: str = Field(min_length=1, description="Plain-English root cause from the logs.")
    confidence: int = Field(ge=0, le=100, description="0–100 self-rated confidence.")
    culprit_process: str = Field(
        min_length=1,
        description="The component/process/class at fault, e.g. 'spring:DataSource' or 'pid 1: node'.",
    )

    @field_validator("reason", "culprit_process", mode="before")
    @classmethod
    def _printable(cls, value: object) -> object:
        # The model read untrusted logs and its answer is printed to a terminal. Cleaned before
        # the length check, so an answer of nothing but control characters is rejected.
        return " ".join(clean_text(value).split()) if isinstance(value, str) else value

    def to_dict(self) -> dict:
        return self.model_dump()
