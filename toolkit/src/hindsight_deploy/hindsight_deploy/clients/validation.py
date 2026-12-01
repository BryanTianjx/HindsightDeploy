"""Hermes / MCP integration validation.

The audit's most important client-side finding: "客户端配置切换成功，不代表
Hermes 已经真正使用外部 Hindsight". Configuration can be written correctly
and still not take effect (wrong file, wrong key, client not restarted,
credentials rejected).

This module runs the full chain the audit asks for:

    Config Validation -> API Health -> MCP Handshake -> Tool Discovery
    -> Bank Access -> Recall Test -> Probe (read-only by default)

Each stage reports its own verdict, so a failure points at the exact broken
link instead of "integration failed".

Probe policy (P2-7)
-------------------
Validation used to write a probe memory into the target bank on every run,
so a *diagnostic* command mutated production data. The probe is now an
explicit, three-state choice:

    read-only  (default) - nothing is written, ever
    write              - a tagged probe memory is retained in the target bank
    cleanup            - previously written probe memories are retired

Retirement is a *soft delete* (``PATCH .../memories/{id}`` with
``{"state": "invalidated"}``): the fact leaves recall/consolidation but stays
in the bank for audit and can be restored. The upstream API has no per-id
hard-delete endpoint, so a soft delete is the only available "delete".
"""
from __future__ import annotations

import urllib.parse
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from ..memory.api_client import HindsightAPIError, HindsightClient
from ..memory.mcp_client import mcp_handshake, mcp_tools

# Every probe this module writes carries this tag, so cleanup can find the
# probes it wrote and only those.
PROBE_TAG = "hindsight-deploy-probe"
# Distinctive text prefix of a probe memory, used as a secondary match when
# the server does not surface the tag on a listed memory unit.
PROBE_MARKER = "hindsight-deploy connectivity probe"
# How many memory units to scan per page while looking for probes.
PROBE_PAGE_SIZE = 200
# Upper bound on the number of pages scanned during cleanup.
PROBE_MAX_PAGES = 10


class ProbeMode(str, Enum):
    """What the validation run is allowed to do to the target bank."""

    READ_ONLY = "read-only"
    WRITE = "write"
    CLEANUP = "cleanup"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


@dataclass
class Stage:
    name: str
    ok: bool
    detail: str = ""
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail,
                "evidence": self.evidence}


@dataclass
class ClientValidation:
    """Result of a full client integration validation."""
    client: str
    stages: List[Stage] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(s.ok for s in self.stages)

    def add(self, name: str, ok: bool, detail: str = "", **evidence: Any) -> None:
        self.stages.append(Stage(name, ok, detail, evidence))

    def add_stage(self, stage: Stage) -> None:
        """Append an already-built stage (keeps its evidence)."""
        self.stages.append(stage)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "client": self.client,
            "ok": self.ok,
            "passed": sum(1 for s in self.stages if s.ok),
            "failed": sum(1 for s in self.stages if not s.ok),
            "stages": [s.to_dict() for s in self.stages],
        }


def _resolve_probe_mode(probe_mode: Any = None,
                        skip_write_test: bool = False) -> ProbeMode:
    """Normalise the probe policy.

    ``probe_mode`` wins when given. ``skip_write_test=True`` is the legacy
    spelling of "do not write" and always downgrades to read-only. The
    default is read-only: a validation run must not mutate the target bank
    unless the operator explicitly asks for a write probe (P2-7).
    """
    if probe_mode is not None:
        mode = ProbeMode(str(probe_mode))
        if skip_write_test and mode is ProbeMode.WRITE:
            return ProbeMode.READ_ONLY
        return mode
    return ProbeMode.READ_ONLY


def _is_probe_item(item: Any) -> bool:
    """True when a listed memory unit is one of our probes."""
    if not isinstance(item, dict):
        return False
    tags = item.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    if PROBE_TAG in tags:
        return True
    metadata = item.get("metadata") or {}
    if isinstance(metadata, dict):
        for value in metadata.values():
            if value == PROBE_TAG:
                return True
            if isinstance(value, (list, tuple)) and PROBE_TAG in value:
                return True
    text = str(item.get("text") or item.get("content") or "")
    return PROBE_MARKER.lower() in text.lower()


def _invalidate_memory(api: Any, bank_id: str, memory_id: str,
                       reason: str) -> Any:
    """Soft-delete one memory unit (reversible, kept for audit).

    The upstream API exposes no per-id hard delete, so retirement is
    ``PATCH /v1/{tenant}/banks/{bank}/memories/{id}`` with
    ``{"state": "invalidated"}``. The request is issued through the
    toolkit's own client so the tenant / base-url / auth handling stays in
    one place instead of being re-implemented here.
    """
    payload = {"state": "invalidated", "reason": reason}
    updater = getattr(api, "update_memory", None)
    if callable(updater):
        return updater(bank_id, memory_id, payload)
    request = getattr(api, "_request", None)
    if callable(request):
        tenant = urllib.parse.quote(getattr(api, "tenant", "default"), safe="")
        bank = urllib.parse.quote(bank_id, safe="")
        memory = urllib.parse.quote(memory_id, safe="")
        return request("PATCH",
                       f"/v1/{tenant}/banks/{bank}/memories/{memory}",
                       payload)
    raise HindsightAPIError(
        f"cannot retire probe memory {memory_id}: client {type(api).__name__} "
        f"offers no update_memory/_request entry point")


def cleanup_probe_memories(api: Any, bank_id: str,
                           reason: str = "hindsight-deploy validation probe cleanup") -> Dict[str, Any]:
    """Retire every probe memory this toolkit wrote into *bank_id*.

    Only memories carrying :data:`PROBE_TAG` (or the distinctive probe text)
    are touched — a probe cleanup never removes user memories.
    """
    found: List[Dict[str, Any]] = []
    for page in range(PROBE_MAX_PAGES):
        try:
            doc = api.list_memories(bank_id, limit=PROBE_PAGE_SIZE,
                                    offset=page * PROBE_PAGE_SIZE)
        except TypeError:
            doc = api.list_memories(bank_id)
        items = doc.get("items") or [] if isinstance(doc, dict) else []
        for item in items:
            if _is_probe_item(item):
                found.append(item)
        if len(items) < PROBE_PAGE_SIZE:
            break

    invalidated: List[str] = []
    skipped: List[str] = []
    errors: List[str] = []
    for item in found:
        memory_id = item.get("id") or item.get("memory_id")
        if not memory_id:
            continue
        # Only raw facts (world/experience) can be curated; observations are
        # derived and are recomputed when their sources are invalidated.
        fact_type = item.get("fact_type") or item.get("type")
        if fact_type and fact_type not in {"world", "experience"}:
            skipped.append(str(memory_id))
            continue
        if str(item.get("state") or "").lower() == "invalidated":
            skipped.append(str(memory_id))
            continue
        try:
            _invalidate_memory(api, bank_id, str(memory_id), reason)
            invalidated.append(str(memory_id))
        except HindsightAPIError as exc:
            errors.append(f"{memory_id}: {exc}")
    return {
        "bank_id": bank_id,
        "found": len(found),
        "invalidated": invalidated,
        "skipped": skipped,
        "errors": errors,
        "mode": "soft delete (invalidated, reversible, kept for audit)",
    }


def validate_client(client_name: str, api_url: str, bank_id: Optional[str] = None,
                    timeout: float = 120.0, allow_insecure: bool = False,
                    skip_write_test: bool = False,
                    probe_mode: Any = None) -> ClientValidation:
    """Run the full validation chain for one client.

    ``probe_mode`` is one of :class:`ProbeMode` (``read-only`` — the
    default, ``write`` or ``cleanup``). ``skip_write_test`` is kept for
    backward compatibility and means "do not write" (read-only).
    """
    from .adapters import get_adapter

    mode = _resolve_probe_mode(probe_mode, skip_write_test)
    result = ClientValidation(client=client_name)

    # ── 1. Config validation ─────────────────────────────────────────────
    try:
        adapter = get_adapter(client_name, api_url)
        config_report = adapter.verify()
        result.add("config", bool(config_report.get("ok")),
                   "client configuration points at Hindsight",
                   config=config_report)
    except Exception as exc:  # noqa: BLE001 - report verbatim
        result.add("config", False, f"adapter error: {exc}")

    # ── 2. API health ────────────────────────────────────────────────────
    try:
        api = HindsightClient(base_url=api_url, timeout=timeout,
                              allow_insecure=allow_insecure)
        health = api.health()
        healthy = isinstance(health, dict) and health.get("status") == "healthy"
        result.add("api_health", healthy,
                   f"status={(health or {}).get('status') if isinstance(health, dict) else 'unknown'}",
                   database=(health or {}).get("database") if isinstance(health, dict) else None)
    except HindsightAPIError as exc:
        result.add("api_health", False, str(exc)[:200])
        return result

    # ── 3. MCP handshake ─────────────────────────────────────────────────
    session_id = ""
    try:
        session_id = mcp_handshake(api_url)
        result.add("mcp_handshake", True, f"session {session_id[:12]}…")
    except Exception as exc:  # noqa: BLE001 - report verbatim
        result.add("mcp_handshake", False, str(exc)[:200])
        return result

    # ── 4. Tool discovery ────────────────────────────────────────────────
    try:
        tools = mcp_tools(api_url, session_id)
        result.add("tool_discovery", bool(tools), f"{len(tools)} tools",
                   tools=tools[:20])
    except Exception as exc:  # noqa: BLE001 - report verbatim
        result.add("tool_discovery", False, str(exc)[:200])
        return result

    # ── 5. Bank access ───────────────────────────────────────────────────
    try:
        banks = api.bank_ids()
        result.add("bank_access", bool(banks), f"{len(banks)} banks", banks=banks)
    except HindsightAPIError as exc:
        result.add("bank_access", False, str(exc)[:200])
        return result

    target_bank = bank_id or (banks[0] if banks else None)
    if not target_bank:
        result.add("recall", False, "no bank available to test against")
        return result

    # ── 6. Recall test ───────────────────────────────────────────────────
    try:
        recalled = api.recall(target_bank, "hindsight deployment connectivity probe")
        results = recalled.get("results", []) if isinstance(recalled, dict) else []
        result.add("recall", True, f"{len(results)} results from {target_bank}",
                   result_count=len(results))
    except HindsightAPIError as exc:
        result.add("recall", False, str(exc)[:200])

    # ── 7. Probe stage — read-only unless explicitly asked otherwise ────
    if mode is ProbeMode.READ_ONLY:
        result.add("retain", True, "skipped (read-only mode — nothing was written)",
                   probe_mode=mode.value, wrote=False)
        return result

    if mode is ProbeMode.WRITE:
        marker = f"{PROBE_MARKER} {uuid.uuid4().hex[:12]}"
        try:
            api.retain(target_bank, marker, context="deployment-connectivity-probe",
                       tags=[PROBE_TAG])
            result.add("retain", True, "marker written",
                       probe_mode=mode.value, wrote=True,
                       note=f"a probe memory was written to {target_bank}; it is "
                            f"tagged '{PROBE_TAG}' and can be retired with "
                            f"'hindsight-deploy validate --cleanup-probes'")
        except HindsightAPIError as exc:
            result.add("retain", False, str(exc)[:200], probe_mode=mode.value,
                       wrote=False)
        return result

    # cleanup mode
    try:
        summary = cleanup_probe_memories(api, target_bank)
        ok = not summary["errors"]
        detail = (f"{len(summary['invalidated'])} of {summary['found']} probe(s) retired"
                  if ok else f"{len(summary['errors'])} probe(s) could not be retired")
        result.add("cleanup", ok, detail, probe_mode=mode.value, **summary)
    except HindsightAPIError as exc:
        result.add("cleanup", False, str(exc)[:200], probe_mode=mode.value)

    return result


__all__ = ["validate_client", "ClientValidation", "Stage", "ProbeMode",
           "cleanup_probe_memories", "PROBE_TAG", "PROBE_MARKER"]
