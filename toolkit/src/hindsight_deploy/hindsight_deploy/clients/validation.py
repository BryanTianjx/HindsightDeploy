"""Hermes / MCP integration validation.

The audit's most important client-side finding: "客户端配置切换成功，不代表
Hermes 已经真正使用外部 Hindsight". Configuration can be written correctly
and still not take effect (wrong file, wrong key, client not restarted,
credentials rejected).

This module runs the full chain the audit asks for:

    Config Validation -> API Health -> MCP Handshake -> Tool Discovery
    -> Bank Access -> Recall Test -> Retain Test

Each stage reports its own verdict, so a failure points at the exact broken
link instead of "integration failed".
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..memory.api_client import HindsightAPIError, HindsightClient
from ..memory.mcp_client import mcp_call, mcp_handshake, mcp_tools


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


def validate_client(client_name: str, api_url: str, bank_id: Optional[str] = None,
                    timeout: float = 120.0, allow_insecure: bool = False,
                    skip_write_test: bool = False) -> ClientValidation:
    """Run the full validation chain for one client."""
    from .adapters import get_adapter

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

    # ── 7. Retain test (writes a uniquely tagged marker) ─────────────────
    if skip_write_test:
        result.add("retain", True, "skipped (--skip-write-test)")
        return result
    marker = f"hindsight-deploy connectivity probe {uuid.uuid4().hex[:12]}"
    try:
        api.retain(target_bank, marker, context="deployment-connectivity-probe",
                   tags=["hindsight-deploy-probe"])
        result.add("retain", True, "marker written",
                   note="a probe memory was written to the target bank; it is "
                        "tagged 'hindsight-deploy-probe' and can be retired")
    except HindsightAPIError as exc:
        result.add("retain", False, str(exc)[:200])

    return result


__all__ = ["validate_client", "ClientValidation", "Stage"]
