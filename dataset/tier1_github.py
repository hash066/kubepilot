"""Tier 1a — the open-source graveyard (GitHub Issues).

Developers paste their most catastrophic, edge-case logs into GitHub issues every day.
This scraper hits the GitHub Search API for bug/crash issues in large, complex repos,
extracts the fenced code blocks (```...```) — the raw, real-world crash dumps — and writes
them as unlabeled RawSamples. Labeling happens later (label.py); the issue's labels/title
become a weak ``reason_hint``, never the label itself.

Requires a token: set ``GITHUB_TOKEN`` (a classic or fine-grained PAT, read-only is fine).
Respects rate limits with backoff. stdlib + ``requests``.

    python -m dataset.tier1_github --max-per-repo 40
"""

from __future__ import annotations

import argparse
import os
import re
import time

import requests

from .common import RAW, RawSample, dedup, write_jsonl

GH_SEARCH = "https://api.github.com/search/issues"

# repo -> framework tag. Big, complex projects where crash logs are richest.
REPOS: dict[str, str] = {
    "spring-projects/spring-boot": "spring",
    "nodejs/node": "nodejs",
    "django/django": "django",
    "rails/rails": "rails",
    "golang/go": "go",
    "dotnet/runtime": "dotnet",
    "postgres/postgres": "postgres",
    "redis/redis": "redis",
    "kubernetes/kubernetes": "kubernetes",
    "elastic/elasticsearch": "jvm",
}

_FENCE = re.compile(r"```[a-zA-Z0-9]*\n(.*?)```", re.DOTALL)
# Heuristic: a fenced block is a "log" if it smells like one.
_LOGGISH = re.compile(
    r"(Exception|Error|Traceback|panic:|at [\w.$]+\(|FATAL|caused by|stack trace|"
    r"\bERROR\b|errno|SIGSEGV|OOM|undefined|nil pointer|cannot|failed)",
    re.IGNORECASE,
)


def _headers() -> dict[str, str]:
    token = os.environ.get("GITHUB_TOKEN", "")
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _get(url: str, params: dict) -> dict:
    for attempt in range(6):
        r = requests.get(url, headers=_headers(), params=params, timeout=30)
        if r.status_code == 403 and "rate limit" in r.text.lower():
            reset = int(r.headers.get("X-RateLimit-Reset", "0"))
            wait = max(2, reset - int(time.time())) if reset else 2 ** attempt
            time.sleep(min(wait, 60))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("GitHub API: exhausted retries")


def _extract_logs(body: str) -> list[str]:
    out = []
    for m in _FENCE.finditer(body or ""):
        block = m.group(1).strip()
        if 3 <= block.count("\n") <= 200 and _LOGGISH.search(block):
            out.append(block)
    return out


def scrape(max_per_repo: int = 40) -> list[RawSample]:
    samples: list[RawSample] = []
    for repo, framework in REPOS.items():
        query = f"repo:{repo} is:issue label:bug in:body"
        try:
            data = _get(GH_SEARCH, {"q": query, "per_page": min(max_per_repo, 100),
                                    "sort": "created", "order": "desc"})
        except Exception as exc:  # noqa: BLE001 — one repo failing shouldn't kill the run
            print(f"  ! {repo}: {exc}")
            continue
        n = 0
        for item in data.get("items", []):
            for log in _extract_logs(item.get("body", "")):
                samples.append(RawSample(
                    log=log, source="github", framework=framework,
                    reason_hint=item.get("title", "")[:160], url=item.get("html_url", ""),
                    meta={"repo": repo, "issue": item.get("number")},
                ))
                n += 1
        print(f"  {repo}: {n} log blocks from {len(data.get('items', []))} issues")
        time.sleep(2)  # be polite to the search API
    return samples


def main() -> int:
    ap = argparse.ArgumentParser(description="Scrape crash logs from GitHub issues.")
    ap.add_argument("--max-per-repo", type=int, default=40)
    args = ap.parse_args()

    if not os.environ.get("GITHUB_TOKEN"):
        print("note: GITHUB_TOKEN not set — unauthenticated limit is ~10 req/min.")
    print("Scraping GitHub issues…")
    samples = dedup([s.to_dict() for s in scrape(args.max_per_repo)])
    out = RAW / "github.jsonl"
    n = write_jsonl(out, samples)
    print(f"wrote {n} deduped samples -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
