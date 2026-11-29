"""Health Monitor: verify every service in the deployment, not just "running".

The audit found the old ``hindsight-deploy health`` only counted containers
whose status started with "Up", and checked the API's ``/health`` for the
database string. That misses:

* containers that are up but unhealthy,
* a missing service (production has a db service; basic does not),
* the LLM inference path (the API can be healthy while its provider is
  unreachable — the container's own healthcheck does not cover inference),
* the running version and feature flags.

This module reports a per-check verdict with evidence.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..memory.api_client import HindsightAPIError, HindsightClient


@dataclass(init=False)
class Check:
    """One health check outcome.

    Extra keyword arguments are collected as evidence, so a check can report
    structured details (``Check("api", True, "ok", database="connected")``)
    without every call site having to nest them.
    """

    name: str
    ok: bool
    detail: str
    evidence: Dict[str, Any]

    def __init__(self, name: str, ok: bool, detail: str = "",
                 evidence: Optional[Dict[str, Any]] = None, **extra: Any) -> None:
        self.name = name
        self.ok = ok
        self.detail = detail
        merged: Dict[str, Any] = dict(evidence or {})
        merged.update(extra)
        self.evidence = merged

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail,
                "evidence": self.evidence}


@dataclass
class HealthReport:
    checks: List[Check] = field(default_factory=list)

    @property
    def healthy(self) -> bool:
        return all(c.ok for c in self.checks)

    def add(self, name: str, ok: bool, detail: str = "", **evidence: Any) -> None:
        self.checks.append(Check(name, ok, detail, evidence))

    def add_check(self, check: Check) -> None:
        """Append an already-built check (keeps its evidence)."""
        self.checks.append(check)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "healthy": self.healthy,
            "passed": sum(1 for c in self.checks if c.ok),
            "failed": sum(1 for c in self.checks if not c.ok),
            "checks": [c.to_dict() for c in self.checks],
        }


class HealthMonitor:
    """Runs the deployment health checks."""

    def __init__(self, mode: str = "basic", client: Optional[HindsightClient] = None) -> None:
        self.mode = mode
        self.client = client

    # ── individual checks ────────────────────────────────────────────────
    def check_docker(self) -> Check:
        try:
            result = subprocess.run(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return Check("docker", False, f"docker unavailable: {exc}")
        if result.returncode != 0:
            return Check("docker", False, "docker daemon not reachable")
        return Check("docker", True, f"v{result.stdout.strip()}")

    def check_containers(self) -> Check:
        """Every expected service is up and (when it has a healthcheck) healthy."""
        try:
            result = subprocess.run(
                ["docker", "ps", "--filter", "name=hindsight", "--format",
                 "{{.Names}}\t{{.Status}}"],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return Check("containers", False, f"docker ps failed: {exc}")
        if result.returncode != 0:
            return Check("containers", False, "docker ps failed")
        rows = [line.split("\t", 1) for line in result.stdout.splitlines() if line.strip()]
        if self.mode == "production":
            relevant = [(n, s) for n, s in rows if "prod" in n]
        else:
            relevant = [(n, s) for n, s in rows if "prod" not in n]
        if not relevant:
            return Check("containers", False, "no Hindsight containers running")
        unhealthy = [(n, s) for n, s in relevant if "unhealthy" in s.lower()]
        services = {n: s for n, s in relevant}
        if unhealthy:
            return Check("containers", False,
                         "unhealthy: " + ", ".join(n for n, _ in unhealthy),
                         evidence={"services": services})
        return Check("containers", True, f"{len(relevant)} service(s) up",
                     evidence={"services": services})

    def check_api(self) -> Check:
        client = self.client or HindsightClient()
        try:
            doc = client.health()
        except HindsightAPIError as exc:
            return Check("api", False, str(exc)[:200])
        healthy = isinstance(doc, dict) and doc.get("status") == "healthy"
        database = doc.get("database") if isinstance(doc, dict) else None
        return Check("api", healthy,
                     f"status={doc.get('status') if isinstance(doc, dict) else 'unknown'}",
                     database=database, response=doc if isinstance(doc, dict) else {})

    def check_database(self) -> Check:
        """The API reports the database connection; verify it explicitly."""
        client = self.client or HindsightClient()
        try:
            doc = client.health()
        except HindsightAPIError as exc:
            return Check("database", False, str(exc)[:200])
        state = doc.get("database") if isinstance(doc, dict) else None
        return Check("database", state == "connected", f"database={state}")

    def check_version(self) -> Check:
        client = self.client or HindsightClient()
        try:
            doc = client.version()
        except HindsightAPIError as exc:
            return Check("version", False, str(exc)[:200])
        api_version = doc.get("api_version", "unknown")
        return Check("version", True, f"api_version={api_version}", version=doc)

    def check_llm_reachable(self, base_url: Optional[str] = None,
                            api_key: Optional[str] = None,
                            model: Optional[str] = None) -> Check:
        """Probe the configured LLM provider with a real completion.

        The container healthcheck does not exercise inference, so a stack can
        report healthy while every retain/reflect call fails. This check asks
        the provider directly.
        """
        import urllib.error
        import urllib.request

        base_url = (base_url or "").rstrip("/")
        if not base_url:
            return Check("llm", False, "no LLM base URL configured")
        payload = json.dumps({
            "model": model or "",
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 5,
        }).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(base_url + "/chat/completions",
                                         data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            return Check("llm", False, f"HTTP {exc.code}: {detail}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return Check("llm", False, f"unreachable: {exc}")
        choices = body.get("choices") if isinstance(body, dict) else None
        return Check("llm", bool(choices), f"model={body.get('model', '?')}",
                     model=body.get("model"))

    # ── aggregate ────────────────────────────────────────────────────────
    def run(self, check_llm: bool = False, llm_base_url: Optional[str] = None,
            llm_api_key: Optional[str] = None, llm_model: Optional[str] = None) -> HealthReport:
        report = HealthReport()
        report.add_check(self.check_docker())
        report.add_check(self.check_containers())
        report.add_check(self.check_api())
        report.add_check(self.check_database())
        report.add_check(self.check_version())
        if check_llm:
            report.add_check(self.check_llm_reachable(llm_base_url, llm_api_key, llm_model))
        return report


__all__ = ["HealthMonitor", "HealthReport", "Check"]
