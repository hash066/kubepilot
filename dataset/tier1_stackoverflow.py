"""Tier 1b — Stack Overflow via BigQuery (runner for tier1_stackoverflow.sql).

Executes the companion SQL against the public SO dataset, strips HTML entities/tags out of
the extracted code block, infers a framework tag from the question's tags, and writes
unlabeled RawSamples. The accepted-answer text (if any) is stashed in ``meta`` as a strong
hint for the labeler — but it is never the label.

Requires ``google-cloud-bigquery`` and GCP credentials (a billing-enabled project):
    export GOOGLE_CLOUD_PROJECT=your-project
    gcloud auth application-default login    # or a service-account key

    python -m dataset.tier1_stackoverflow --rows 2000 [--dry-run]
"""

from __future__ import annotations

import argparse
import html
import os
import re

from .common import RAW, RawSample, dedup, write_jsonl

_TAG = re.compile(r"\|?([^|]+)\|?")
_FRAMEWORK_BY_TAG = {
    "spring-boot": "spring", "node.js": "nodejs", "django": "django", "flask": "flask",
    "ruby-on-rails": "rails", "go": "go", ".net": "dotnet", "postgresql": "postgres",
    "redis": "redis", "nginx": "nginx", "kubernetes": "kubernetes", "jvm": "jvm",
}


def _framework(tags: str) -> str:
    tags = (tags or "").lower()
    for tag, fw in _FRAMEWORK_BY_TAG.items():
        if tag in tags:
            return fw
    return "unknown"


def _clean(code_html: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", code_html or "")).strip()


def run(rows: int, dry_run: bool) -> list[RawSample]:
    from google.cloud import bigquery  # lazy import — only needed for this tier

    sql = (RAW.parent.parent / "tier1_stackoverflow.sql").read_text(encoding="utf-8")
    client = bigquery.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT"))
    cfg = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("row_limit", "INT64", rows)],
        dry_run=dry_run,
    )
    job = client.query(sql, job_config=cfg)
    if dry_run:
        gb = job.total_bytes_processed / 1e9
        print(f"dry run: this query would scan ~{gb:.2f} GB")
        return []

    samples: list[RawSample] = []
    for r in job.result():
        log = _clean(r["code_block"])
        if not log:
            continue
        samples.append(RawSample(
            log=log, source="stackoverflow", framework=_framework(r["tags"]),
            reason_hint=(r["title"] or "")[:160], url=r["url"],
            meta={"accepted_answer": _clean(r["accepted_answer_html"])[:1500]},
        ))
    return samples


def main() -> int:
    ap = argparse.ArgumentParser(description="Extract SO crash logs via BigQuery.")
    ap.add_argument("--rows", type=int, default=2000)
    ap.add_argument("--dry-run", action="store_true", help="estimate bytes scanned, write nothing")
    args = ap.parse_args()

    print("Querying Stack Overflow public dataset…")
    samples = run(args.rows, args.dry_run)
    if args.dry_run:
        return 0
    out = RAW / "stackoverflow.jsonl"
    n = write_jsonl(out, dedup([s.to_dict() for s in samples]))
    print(f"wrote {n} deduped samples -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
