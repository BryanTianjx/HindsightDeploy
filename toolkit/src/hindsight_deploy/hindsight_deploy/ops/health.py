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

Container discovery is Compose-driven
-------------------------------------
The first implementation discovered containers by *name* substring
(``docker ps --filter name=hindsight``) and counted the hits. That is too
weak in three ways:

* it cannot tell which Compose *service* a container belongs to,
* it counts optional sidecars (the profile-gated llama.cpp container) as if
  they were required services,
* it passes while a required service is gone: in production the db
  container keeps running while the API container has stopped, and the
  check still reported "2 service(s) up".

The monitor now resolves the service list from the deployment's own compose
file and probes each service individually with
``docker compose -f <file> -p <project> ps -q --all <service>``. A service
whose container cannot be resolved is *missing* and fails the report.

Per service the monitor reports three separate dimensions (the audit asks
for them not to be collapsed into one boolean):

* startup status — does the container exist and is it running,
* health status — is the container's healthcheck ``healthy`` (a container
  without a healthcheck is never judged unhealthy),
* dependency status — are the services this one depends on present and
  ready (``service_healthy`` means the dependency must be healthy).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..app import get_compose_file, get_project_name
from ..memory.api_client import HindsightAPIError, HindsightClient

# Every docker/compose probe is a short, read-only query.
COMMAND_TIMEOUT = 30

# Last-resort service list, used only when the compose file cannot be read
# (e.g. an installed wheel without the deploy/ tree). The compose file
# itself stays the source of truth whenever it is available.
FALLBACK_REQUIRED_SERVICES: Dict[str, Tuple[str, ...]] = {
    "basic": ("hindsight",),
    "production": ("db", "hindsight"),
}

HEALTH_STATES = ("healthy", "unhealthy", "starting", "none")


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


@dataclass
class ServiceSpec:
    """What the compose file declares about one service."""

    name: str
    required: bool
    profiles: List[str] = field(default_factory=list)
    has_healthcheck: bool = False
    depends_on: List[str] = field(default_factory=list)
    conditions: Dict[str, str] = field(default_factory=dict)


@dataclass
class ServiceState:
    """What Docker reports about one service's container."""

    name: str
    exists: bool = False
    container_id: Optional[str] = None
    state: Optional[str] = None
    health: Optional[str] = None
    #: Set when the probe itself failed (compose could not be run). This is
    #: different from "the container does not exist": the service state is
    #: unknown, not absent.
    probe_error: Optional[str] = None


@dataclass
class ServiceProbe:
    """A service plus the container state that was observed for it."""

    spec: ServiceSpec
    state: ServiceState
    required: bool


def _profile_enabled(profiles: Sequence[str]) -> bool:
    """True when Compose has the profile(s) enabled in this environment.

    ``COMPOSE_PROFILES`` is Compose's own environment switch for
    ``--profile``; a deployment that exports it has opted into the profiled
    services, so those services become required.
    """
    if not profiles:
        return False
    raw = os.environ.get("COMPOSE_PROFILES", "")
    declared = {p.strip() for p in re.split(r"[,\s]+", raw) if p.strip()}
    return any(p in declared for p in profiles)


def _spec_from_compose(name: str, config: Any) -> ServiceSpec:
    """Build a :class:`ServiceSpec` from one compose service definition."""
    config = config if isinstance(config, dict) else {}
    profiles = config.get("profiles") or []
    if isinstance(profiles, str):
        profiles = [profiles]
    depends_on = config.get("depends_on") or {}
    if isinstance(depends_on, (list, tuple)):
        depends_on = {dep: {} for dep in depends_on}
    conditions: Dict[str, str] = {}
    for dep, dep_config in depends_on.items():
        condition = ""
        if isinstance(dep_config, dict):
            condition = str(dep_config.get("condition") or "")
        conditions[str(dep)] = condition
    return ServiceSpec(
        name=name,
        # A service without profiles is started by every `compose up`; a
        # profiled service only runs when its profile is enabled.
        required=not profiles,
        profiles=[str(p) for p in profiles],
        has_healthcheck=bool(config.get("healthcheck")),
        depends_on=sorted(conditions),
        conditions=conditions,
    )


def _parse_state(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse a container state into ``(state, health)``.

    Accepts the ``docker inspect --format '{{json .State}}'`` payload, a
    full ``docker inspect`` document, or a ``state|health`` string.
    """
    text = (raw or "").strip()
    if not text:
        return None, None
    document: Any = None
    try:
        document = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        document = None
    if isinstance(document, list) and document:
        document = document[0]
    if isinstance(document, dict):
        payload = document.get("State")
        if not isinstance(payload, dict):
            payload = document
        health = payload.get("Health")
        health_status = health.get("Status") if isinstance(health, dict) else None
        status = payload.get("Status")
        return (
            str(status) if status else None,
            str(health_status) if health_status else None,
        )
    parts = [part.strip() for part in text.split("|")]
    state = parts[0] or None
    health = None
    if len(parts) > 1 and parts[1].lower() in HEALTH_STATES:
        health = parts[1].lower()
    return state, health


class HealthMonitor:
    """Runs the deployment health checks."""

    def __init__(self, mode: str = "basic", client: Optional[HindsightClient] = None,
                 compose_file: Optional[Path] = None,
                 project_name: Optional[str] = None) -> None:
        self.mode = mode
        self.client = client
        # Optional overrides, used by the tests to point at a fixture
        # compose file. Production callers rely on the deployment's own
        # compose file and project name.
        self.compose_file = compose_file
        self.project_name = project_name
        # One health report is one snapshot of the deployment: the service
        # probes are resolved once and reused by every consumer.
        self._probe_cache: Optional[Tuple[List[ServiceProbe], str]] = None

    # ── compose service discovery ───────────────────────────────────────
    def _compose_paths(self) -> Tuple[Optional[Path], str]:
        """Return ``(compose_file, project_name)`` for this deployment."""
        if self.compose_file is not None:
            return self.compose_file, self.project_name or get_project_name(self.mode)
        try:
            return get_compose_file(self.mode), get_project_name(self.mode)
        except ValueError:
            return None, ""

    def _load_services(self, compose_file: Optional[Path]) -> Tuple[Dict[str, ServiceSpec], str]:
        """Read the service list from the compose file.

        Returns the services plus a note describing any fallback that was
        used, so the report stays auditable.
        """
        parsed: Any = None
        note = ""
        if compose_file is not None:
            try:
                import yaml

                parsed = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
            except Exception as exc:  # any read/parse problem falls back
                note = f"compose file unreadable ({exc}); using built-in service list"
                parsed = None
        services: Dict[str, ServiceSpec] = {}
        if isinstance(parsed, dict) and isinstance(parsed.get("services"), dict):
            for name, config in parsed["services"].items():
                services[str(name)] = _spec_from_compose(str(name), config)
        if not services:
            if not note:
                note = "compose file declares no services; using built-in service list"
            services = {
                name: ServiceSpec(name=name, required=True)
                for name in FALLBACK_REQUIRED_SERVICES.get(self.mode, ("hindsight",))
            }
        return services, note

    def _compose_ps(self, compose_file: Optional[Path], project: str, service: str,
                    profiles: Sequence[str] = ()) -> Tuple[Optional[str], Optional[str]]:
        """Resolve one service's container id via Compose.

        Returns ``(container_id, error)``; a missing container is not an
        error, it is a service that is not running.
        """
        if compose_file is None:
            return None, "no compose file for this deployment"
        command = ["docker", "compose"]
        env_file = compose_file.parent / ".env"
        if not env_file.is_file():
            # The compose files interpolate required variables
            # (${HINDSIGHT_IMAGE_TAG:?...}), so the file cannot even be
            # parsed without an env file. Fall back to the checked-in
            # example purely for interpolation — `compose ps` is read-only
            # and never creates anything, so the values are only used to
            # resolve the service list. Without this, an undeployed
            # production profile would report "probe failed" instead of
            # the accurate "service missing".
            example = compose_file.parent / ".env.example"
            if example.is_file():
                env_file = example
        if env_file.is_file():
            command.extend(["--env-file", str(env_file)])
        command.extend(["-f", str(compose_file), "-p", project])
        for profile in profiles:
            # `--profile` is a global `docker compose` option; without it
            # Compose does not resolve a service that belongs to an
            # inactive profile.
            command.extend(["--profile", profile])
        command.extend(["ps", "-q", "--all", service])
        try:
            result = subprocess.run(
                command,
                capture_output=True, text=True, timeout=COMMAND_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return None, f"compose ps failed: {exc}"
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            return None, (f"compose ps failed: {stderr[:200]}" if stderr
                          else "compose ps failed")
        ids = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
        return (ids[0] if ids else None), None

    def _inspect_state(self, container_id: str) -> Tuple[Optional[str], Optional[str]]:
        """Read the container's runtime state and health status."""
        try:
            result = subprocess.run(
                ["docker", "inspect", "--format", "{{json .State}}", container_id],
                capture_output=True, text=True, timeout=COMMAND_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            return None, None
        if result.returncode != 0:
            return None, None
        return _parse_state(result.stdout)

    def _probe_services(self) -> Tuple[List[ServiceProbe], str]:
        """Probe every compose service and classify it as required or not.

        The result is cached for the lifetime of the monitor: one health
        report is one snapshot of the deployment, and re-probing per
        consumer would double the number of Docker calls (and could
        observe two different states).
        """
        if self._probe_cache is not None:
            return self._probe_cache
        compose_file, project = self._compose_paths()
        services, note = self._load_services(compose_file)
        probes: List[ServiceProbe] = []
        for spec in services.values():
            container_id, error = self._compose_ps(
                compose_file, project, spec.name, spec.profiles)
            state = ServiceState(
                name=spec.name,
                exists=container_id is not None,
                container_id=container_id,
                probe_error=error,
            )
            if container_id:
                state.state, state.health = self._inspect_state(container_id)
            # A profiled service is required when its profile is enabled
            # (COMPOSE_PROFILES) or when the operator actually deployed it
            # (a container for it exists in this project — Compose only
            # creates one when the profile was active at `up` time).
            required = (
                spec.required
                or _profile_enabled(spec.profiles)
                or state.exists
            )
            probes.append(ServiceProbe(spec=spec, state=state, required=required))
        self._probe_cache = (probes, note)
        return probes, note

    # ── per-service verdicts ────────────────────────────────────────────
    @staticmethod
    def _startup_verdict(state: ServiceState) -> Tuple[bool, str]:
        if state.probe_error:
            return False, f"probe failed ({state.probe_error})"
        if not state.exists:
            return False, "missing"
        if state.state == "running":
            return True, "running"
        if state.state:
            return False, f"not running (state={state.state})"
        return False, "unknown state"

    @staticmethod
    def _health_verdict(state: ServiceState) -> Tuple[bool, str]:
        if state.probe_error:
            return False, "unknown (probe failed)"
        if not state.exists:
            return False, "no container"
        if state.state and state.state != "running":
            return False, f"not running (state={state.state})"
        health = (state.health or "").lower()
        if not health or health == "none":
            # No healthcheck configured: never invent an unhealthy verdict.
            return True, "no healthcheck defined"
        if health == "healthy":
            return True, "healthy"
        return False, health

    @staticmethod
    def _dependency_verdict(spec: ServiceSpec,
                            probes: Dict[str, ServiceProbe]) -> Tuple[bool, str]:
        if not spec.depends_on:
            return True, "no dependencies"
        parts: List[str] = []
        ok = True
        for dependency in spec.depends_on:
            probe = probes.get(dependency)
            condition = spec.conditions.get(dependency, "")
            require_healthy = condition == "service_healthy"
            if probe is None or probe.state.probe_error:
                parts.append(f"{dependency}=unknown")
                ok = False
                continue
            if not probe.state.exists:
                parts.append(f"{dependency}=missing")
                ok = False
                continue
            if probe.state.state != "running":
                parts.append(f"{dependency}={probe.state.state}")
                ok = False
                continue
            health = (probe.state.health or "").lower()
            if require_healthy and health != "healthy":
                parts.append(f"{dependency}={health or 'no healthcheck'}")
                ok = False
                continue
            parts.append(f"{dependency}=healthy" if health == "healthy"
                         else f"{dependency}=running")
        return ok, "depends on " + ", ".join(parts)

    def _service_checks(self, probes: List[ServiceProbe]) -> List[Check]:
        """One group of checks per compose service."""
        by_name = {probe.spec.name: probe for probe in probes}
        checks: List[Check] = []
        for probe in probes:
            spec, state = probe.spec, probe.state
            if not probe.required:
                detail = "optional"
                if spec.profiles:
                    detail = ("optional (profile " + ", ".join(spec.profiles)
                              + " not enabled)")
                checks.append(Check(
                    f"service:{spec.name}", True, detail,
                    evidence={
                        "service": spec.name,
                        "required": False,
                        "profiles": spec.profiles,
                        "exists": state.exists,
                        "state": state.state,
                        "health": state.health,
                    },
                ))
                continue
            startup_ok, startup_detail = self._startup_verdict(state)
            health_ok, health_detail = self._health_verdict(state)
            deps_ok, deps_detail = self._dependency_verdict(spec, by_name)
            evidence: Dict[str, Any] = {
                "service": spec.name,
                "required": True,
                "exists": state.exists,
                "state": state.state,
                "health": state.health,
                "container_id": state.container_id,
                "has_healthcheck": spec.has_healthcheck,
                "depends_on": spec.depends_on,
                "startup": startup_detail,
                "health_status": health_detail,
                "dependencies": deps_detail,
            }
            if state.probe_error:
                evidence["error"] = state.probe_error
            checks.append(Check(
                f"service:{spec.name}",
                startup_ok and health_ok and deps_ok,
                f"{spec.name}: {startup_detail}; {health_detail}",
                evidence=evidence,
            ))
            checks.append(Check(
                f"service:{spec.name}:startup", startup_ok, startup_detail,
                evidence={"service": spec.name, "exists": state.exists,
                          "state": state.state, "container_id": state.container_id},
            ))
            checks.append(Check(
                f"service:{spec.name}:health", health_ok, health_detail,
                evidence={"service": spec.name, "health": state.health,
                          "has_healthcheck": spec.has_healthcheck},
            ))
            checks.append(Check(
                f"service:{spec.name}:dependencies", deps_ok, deps_detail,
                evidence={"service": spec.name, "depends_on": spec.depends_on,
                          "conditions": spec.conditions},
            ))
        return checks

    @staticmethod
    def _service_ok(probe: ServiceProbe) -> bool:
        startup_ok, _ = HealthMonitor._startup_verdict(probe.state)
        health_ok, _ = HealthMonitor._health_verdict(probe.state)
        return startup_ok and health_ok

    def _aggregate_check(self, probes: List[ServiceProbe], note: str = "") -> Check:
        """Summary check: are all required services up and healthy?"""
        required = [probe for probe in probes if probe.required]
        healthy = [probe for probe in required if self._service_ok(probe)]
        failing = [probe.spec.name for probe in required if not self._service_ok(probe)]
        services = {
            probe.spec.name: {
                "required": probe.required,
                "exists": probe.state.exists,
                "state": probe.state.state,
                "health": probe.state.health,
                "container_id": probe.state.container_id,
            }
            for probe in probes
        }
        detail = f"{len(healthy)}/{len(required)} required service(s) healthy"
        if failing:
            detail += " (" + ", ".join(failing) + " failing)"
        evidence: Dict[str, Any] = {
            "services": services,
            "required_services": sorted(probe.spec.name for probe in required),
        }
        if note:
            evidence["note"] = note
        return Check("containers", not failing, detail, evidence=evidence)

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
        """Every required Compose service is up and healthy."""
        probes, note = self._probe_services()
        return self._aggregate_check(probes, note)

    def check_services(self) -> List[Check]:
        """Per-service checks (startup / health / dependencies)."""
        probes, _ = self._probe_services()
        return self._service_checks(probes)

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
        for check in self.check_services():
            report.add_check(check)
        report.add_check(self.check_api())
        report.add_check(self.check_database())
        report.add_check(self.check_version())
        if check_llm:
            report.add_check(self.check_llm_reachable(llm_base_url, llm_api_key, llm_model))
        return report


__all__ = ["HealthMonitor", "HealthReport", "Check"]
