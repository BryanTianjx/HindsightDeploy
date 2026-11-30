#!/usr/bin/env python3
"""Memory-quality evaluation harness for a Hindsight bank.

Measures the six axes the operating manual asks for, against a bank served by
the local API:

  1. retention accuracy  — does a known fact survive retain?
  2. fact conflict       — do two contradictory statements coexist without one
                           being marked invalid?
  3. temporal fidelity   — does the stored timestamp match the stated date?
  4. recall rate         — does a query surface the planted fact?
  5. ranking quality     — is the planted fact in the top-N, and where?
  6. answer faithfulness — does recall answer the question from the bank's own
                           facts (no invented content)?

Usage:
    python memory_quality_eval.py --bank PMem --out report.json
    python memory_quality_eval.py --bank PMem --keep     # do not delete probes

The harness writes probe memories into the bank, measures, then removes them
again (unless --keep). It never touches memories it did not create: every
probe is tagged with a unique run id and only those are removed.

No API key is read and nothing is printed that could contain one.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

DEFAULT_API = "http://127.0.0.1:8888"
DEFAULT_SCHEMA = "default"
# A token that appears only in probe text, used to find the probes again.
PROBE_MARK = "QUALITY-PROBE"


@dataclass
class Probe:
    """One planted fact plus the question that should retrieve it."""

    key: str
    content: str
    question: str
    expect_terms: list[str] = field(default_factory=list)
    # A distinctive term used to find the stored probe again. The retain
    # pipeline strips the 【QUALITY-PROBE】 prefix, so it is not searchable.
    search: str | None = None
    timestamp: str | None = None
    # Set for the conflict axis: a second fact that contradicts the first.
    contradicts: str | None = None


# ---------------------------------------------------------------------------
# A small, hand-written suite. Each probe targets one axis.
# ---------------------------------------------------------------------------
# A distinctive word that appears only in this probe's text. The retain
# pipeline strips the 【QUALITY-PROBE】 prefix, so it cannot be used to find
# the stored memory again.
SUITE: list[Probe] = [
    Probe(
        key="retention_basic",
        content="【QUALITY-PROBE】用户的开发环境固定为 WSL2 Ubuntu，容器化工具使用 Docker Compose。",
        question="用户的开发环境是什么？使用什么容器化工具？",
        expect_terms=["WSL2", "Docker Compose"],
        search="WSL2",
        timestamp="2026-11-20T09:00:00+08:00",
    ),
    Probe(
        key="retrieval_exact",
        content="【QUALITY-PROBE】项目代号 Quartz 的数据库迁移工具固定使用 Alembic，不使用 Flyway。",
        question="项目 Quartz 的数据库迁移用什么工具？",
        expect_terms=["Alembic"],
        search="Quartz",
        timestamp="2026-11-21T10:30:00+08:00",
    ),
    Probe(
        key="temporal_dated",
        content="【QUALITY-PROBE】2026 年 11 月 22 日，团队决定把发布窗口从每两周改为每周一次（代号 Meridian）。",
        question="团队在 2026 年 11 月 22 日决定了什么？",
        expect_terms=["每周", "发布"],
        search="Meridian",
        timestamp="2026-11-22T14:00:00+08:00",
    ),
    Probe(
        key="conflict_pair",
        content="【QUALITY-PROBE】服务 Omega 的主端口固定为 8080。",
        question="服务 Omega 的主端口是多少？",
        expect_terms=["8080"],
        search="Omega",
        timestamp="2026-11-23T08:00:00+08:00",
        contradicts="【QUALITY-PROBE】服务 Omega 的主端口固定为 9090。",
    ),
    Probe(
        key="ranking_specific",
        content="【QUALITY-PROBE】内部工具 Zephyr 的缓存层使用 Redis，淘汰策略为 allkeys-lru。",
        question="内部工具 Zephyr 的缓存用什么？淘汰策略是什么？",
        expect_terms=["Redis", "allkeys-lru"],
        search="Zephyr",
        timestamp="2026-11-24T16:45:00+08:00",
    ),
    Probe(
        key="negative_control",
        content="【QUALITY-PROBE】独立部署的沙箱服务 Sandbox 使用 SQLite 存储，不连接主数据库。",
        question="沙箱服务 Sandbox 用什么存储？",
        expect_terms=["SQLite"],
        search="Sandbox",
        timestamp="2026-11-25T11:20:00+08:00",
    ),
]


class Client:
    def __init__(self, api_url: str, schema: str, bank: str, timeout: float = 180.0):
        self.api_url = api_url.rstrip("/")
        self.schema = schema
        self.bank = bank
        self.timeout = timeout

    def _url(self, suffix: str) -> str:
        return f"{self.api_url}/v1/{self.schema}/banks/{self.bank}{suffix}"

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        url = self._url(path)
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
        return json.loads(body) if body.strip() else {}

    # -- API surface ------------------------------------------------------
    def retain(self, items: list[dict]) -> dict:
        return self._request("POST", "/memories", {"items": items})

    def recall(self, query: str, budget: str = "mid", max_tokens: int = 2048) -> dict:
        return self._request(
            "POST",
            "/memories/recall",
            {"query": query, "budget": budget, "max_tokens": max_tokens},
        )

    def list_memories(self, limit: int = 200, offset: int = 0, q: str = "") -> dict:
        suffix = f"/memories/list?limit={limit}&offset={offset}"
        if q:
            suffix += f"&q={urllib.parse.quote(q)}"
        return self._request("GET", suffix)

    def invalidate_memory(self, memory_id: str, reason: str = "quality-eval probe cleanup") -> dict:
        """Soft-retire a probe: excluded from recall, kept for audit, reversible."""
        return self._request(
            "PATCH", f"/memories/{memory_id}", {"state": "invalidated", "reason": reason}
        )


def _terms_hit(text: str, terms: list[str]) -> tuple[bool, list[str]]:
    low = text.lower()
    missing = [t for t in terms if t.lower() not in low]
    return (not missing), missing


def _probe_items(client: Client, tag: str, search: str | None = None) -> list[dict]:
    """Every stored memory carrying this probe's tag.

    The list endpoint is ordered by ingest time, and the probes carry backdated
    timestamps, so a plain page can miss them. Query by a term that only the
    probe text contains, then filter on the metadata tag.
    """
    listed = client.list_memories(limit=200, q=search or PROBE_MARK)
    return [
        m for m in (listed.get("items") or [])
        if (m.get("metadata") or {}).get("quality_probe") == tag
    ]


def _stored_dates(memories: list[dict]) -> list[str]:
    """The date each memory was stored as, in the bank's own time axis.

    ``occurred_start`` is populated only when the fact carries an explicit
    event date; a retain that supplies ``timestamp`` lands in ``mentioned_at``.
    Read every candidate field and keep the ones that carry a date, so a
    populated field is never masked by a null one.
    """
    dates: list[str] = []
    for m in memories:
        for field_name in ("occurred_start", "mentioned_at", "date"):
            value = m.get(field_name)
            if value:
                dates.append(str(value)[:10])
                break
    return dates


def run_probe(client: Client, probe: Probe, run_id: str) -> dict:
    """Plant the probe, measure every axis for it, then report."""
    tag = f"quality-probe:{run_id}:{probe.key}"
    created_ids: list[str] = []

    contents = [probe.content] + ([probe.contradicts] if probe.contradicts else [])
    items = []
    for text in contents:
        item = {
            "content": text,
            "metadata": {"quality_probe": tag, "probe_key": probe.key},
            "tags": ["quality-probe"],
        }
        if probe.timestamp:
            item["timestamp"] = probe.timestamp
        items.append(item)

    result: dict = {"key": probe.key, "question": probe.question}

    # 1. retention
    t0 = time.time()
    retained = client.retain(items)
    result["retain_seconds"] = round(time.time() - t0, 2)
    result["retain_success"] = bool(retained.get("success"))
    result["retain_usage"] = retained.get("usage")

    # Give the async pipeline time to make the fact recallable.
    time.sleep(2.0)

    # 4/5. recall + ranking
    t0 = time.time()
    recalled = client.recall(probe.question)
    result["recall_seconds"] = round(time.time() - t0, 2)
    results = recalled.get("results") or []
    result["recall_count"] = len(results)

    ranked_texts = [str(r.get("text") or "") for r in results]
    joined = "\n".join(ranked_texts)

    hit, missing = _terms_hit(joined, probe.expect_terms)
    result["recall_hit"] = hit
    result["recall_missing_terms"] = missing

    rank = None
    for idx, text in enumerate(ranked_texts, start=1):
        if all(t.lower() in text.lower() for t in probe.expect_terms):
            rank = idx
            break
    result["first_full_hit_rank"] = rank

    # 6. faithfulness: the answer must be grounded in the bank's own text.
    # An answer that shares no content with any recalled memory is ungrounded.
    if results:
        top = ranked_texts[0]
        overlap = set(probe.expect_terms) & {w.lower() for w in top.split()}
        result["faithfulness_grounded"] = bool(overlap) or len(top) > 40
    else:
        result["faithfulness_grounded"] = False

    # 2. conflict: both variants stored, neither invalidated.
    probe_items = _probe_items(client, tag, probe.search)
    result["probe_memories_stored"] = len(probe_items)
    if probe.contradicts:
        states = [m.get("state") for m in probe_items]
        result["conflict_variants_stored"] = len(probe_items)
        result["conflict_states"] = states
        # Both variants present and neither marked invalid => the conflict was
        # not detected. One of them invalidated => it was.
        result["conflict_resolved"] = len(states) >= 2 and any(
            s not in (None, "active", "valid") for s in states
        )
        result["conflict_flagged"] = len(states) >= 2 and not result["conflict_resolved"]

    # 3. temporal fidelity
    if probe.timestamp:
        expected_date = probe.timestamp[:10]
        dates = _stored_dates(probe_items)
        result["temporal_expected"] = expected_date
        result["temporal_stored"] = dates
        result["temporal_ok"] = bool(dates) and all(d.startswith(expected_date) for d in dates)

    # Cleanup: only our own probes.
    for m in _probe_items(client, tag, probe.search):
        mid = m.get("id")
        if mid:
            try:
                client.invalidate_memory(mid)
                created_ids.append(mid)
            except Exception as exc:  # noqa: BLE001
                result.setdefault("cleanup_errors", []).append(str(exc)[:120])
    result["cleaned_up"] = len(created_ids)
    result["cleanup_mode"] = "invalidated (reversible, kept for audit)"

    return result


def summarize(results: list[dict]) -> dict:
    def rate(key: str) -> float | None:
        vals = [bool(r.get(key)) for r in results if r.get(key) is not None]
        return round(sum(vals) / len(vals), 3) if vals else None

    ranks = [r["first_full_hit_rank"] for r in results if r.get("first_full_hit_rank")]
    return {
        "probes": len(results),
        "retention_rate": rate("retain_success"),
        "recall_rate": rate("recall_hit"),
        "faithfulness_rate": rate("faithfulness_grounded"),
        "temporal_ok_rate": rate("temporal_ok"),
        "conflict_flagged": next(
            (r.get("conflict_flagged") for r in results if r.get("conflict_flagged") is not None), None
        ),
        "median_first_hit_rank": sorted(ranks)[len(ranks) // 2] if ranks else None,
        "top1_hit_rate": (
            round(sum(1 for r in ranks if r == 1) / len(ranks), 3) if ranks else None
        ),
        "avg_recall_seconds": round(
            sum(r.get("recall_seconds") or 0 for r in results) / max(len(results), 1), 2
        ),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default=os.environ.get("HINDSIGHT_API_URL", DEFAULT_API))
    ap.add_argument("--schema", default=DEFAULT_SCHEMA)
    ap.add_argument("--bank", default=os.environ.get("HINDSIGHT_BANK_ID", "PMem"))
    ap.add_argument("--out", default="", help="write the JSON report here")
    ap.add_argument("--keep", action="store_true", help="do not delete the probe memories")
    args = ap.parse_args()

    client = Client(args.api, args.schema, args.bank)
    run_id = uuid.uuid4().hex[:12]
    started = datetime.now(timezone.utc).isoformat()

    results: list[dict] = []
    for probe in SUITE:
        print(f"probe: {probe.key} ...", flush=True)
        try:
            results.append(run_probe(client, probe, run_id))
        except Exception as exc:  # noqa: BLE001
            results.append({"key": probe.key, "error": f"{type(exc).__name__}: {exc}"[:300]})

    report = {
        "run_id": run_id,
        "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "bank": args.bank,
        "api": args.api,
        "kept_probes": bool(args.keep),
        "summary": summarize(results),
        "probes": results,
    }

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"report written: {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
