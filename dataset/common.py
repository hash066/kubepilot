"""Shared dataset plumbing: paths, JSONL IO, dedup, and the framework-holdout split.

A *raw sample* is an unlabeled log harvested from some source. A *training pair* is the
final ``(input_lines, label)`` record after augmentation + scrubbing + labeling. Both are
plain dicts on disk (JSONL) so every stage is independently inspectable and resumable.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
RAW = DATA / "raw"            # harvested, unlabeled (one file per tier/source)
LABELED = DATA / "labeled"    # after the Claude labeler
OUT = DATA / "out"            # final train.jsonl / eval.jsonl

for _d in (RAW, LABELED, OUT):
    _d.mkdir(parents=True, exist_ok=True)


@dataclass
class RawSample:
    """An unlabeled crash log from any acquisition tier."""

    log: str                              # raw multi-line log text
    source: str                           # github | stackoverflow | chaos
    framework: str = "unknown"            # one of taxonomy.FRAMEWORKS
    reason_hint: str = ""                 # weak signal (issue label, chaos type) — NOT the label
    url: str = ""                         # provenance
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TrainPair:
    """A finished training example: scrubbed input lines + the strict label."""

    input: list[str]                      # post-scrub log lines (production distribution)
    reason: str
    confidence: int
    culprit_process: str
    source: str
    framework: str
    url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── JSONL IO ──────────────────────────────────────────────────────────────────
def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    n = 0
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            n += 1
    return n


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


# ── dedup ───────────────────────────────────────────────────────────────────--
_WS = re.compile(r"\s+")
_NUM = re.compile(r"\d+")
_HEX = re.compile(r"0x[0-9a-fA-F]+|[0-9a-f]{8,}")


def fingerprint(text: str) -> str:
    """Near-duplicate key: lowercase, strip numbers/hex/whitespace so two crashes that
    differ only in timestamps, PIDs, and addresses collapse to the same fingerprint."""
    t = text.lower()
    t = _HEX.sub("", t)
    t = _NUM.sub("", t)
    t = _WS.sub(" ", t).strip()
    return hashlib.sha1(t.encode("utf-8", "ignore")).hexdigest()


def dedup(rows: Iterable[dict[str, Any]], key: str = "log") -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        fp = fingerprint(str(row.get(key, "")))
        if fp in seen:
            continue
        seen.add(fp)
        out.append(row)
    return out


# ── framework-holdout split ─────────────────────────────────────────────────--
def holdout_split(
    pairs: list[dict[str, Any]],
    holdout_frameworks: set[str],
    *,
    seed: int = 13,
    eval_frac_fallback: float = 0.1,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split into (train, eval). Every pair whose framework is in ``holdout_frameworks``
    goes to eval — so eval measures generalization to stacks absent from train. Pairs in
    non-holdout frameworks are train, with a small random slice also reserved for eval so
    the eval set isn't *only* unseen frameworks."""
    rng = random.Random(seed)
    train, eval_ = [], []
    for p in pairs:
        if p.get("framework") in holdout_frameworks:
            eval_.append(p)
        elif rng.random() < eval_frac_fallback:
            eval_.append(p)
        else:
            train.append(p)
    return train, eval_
