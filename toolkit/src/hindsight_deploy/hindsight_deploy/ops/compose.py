"""Compose-scoped container discovery for the backup/restore subsystem.

Discovering containers with ``docker ps --filter name=hindsight`` is unsafe:
the filter also matches the llama.cpp sidecar (``hindsight-llama``,
``hindsight-prod-llama``) and the PostgreSQL container, so taking the first
match can end up running ``hindsight-admin backup`` inside the model
sidecar. Discovery is therefore scoped to a Compose *service* of a *named
project*, which pins exactly one container per service.

Fail-closed: when a service cannot be resolved to exactly one running
container, this raises ``ContainerResolutionError`` instead of falling back
to a guessed container name.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

# Compose service names (deploy/compose/{basic,production}/hindsight.yaml).
# `llama` is deliberately absent: the model sidecar is never a data target.
API_SERVICE = "hindsight"
DB_SERVICE = "db"


class ContainerResolutionError(RuntimeError):
    """Raised when a Compose service cannot be resolved to one container."""


@dataclass(frozen=True)
class ResolvedContainer:
    """One container of one Compose service."""

    service: str
    container_id: str
    name: Optional[str] = None

    @property
    def handle(self) -> str:
        """Identifier to hand to `docker exec` / `docker cp`."""
        return self.container_id

    @property
    def display(self) -> str:
        """Human-readable identity (the container name when it can be read)."""
        return self.name or self.container_id


def compose_args(compose_file: Path, project_name: str, command: List[str],
                 env_file: Optional[Path] = None) -> List[str]:
    """Build a `docker compose` argv pinned to a compose file and project.

    The compose file and the project name are what make the lookup
    unambiguous: the same service name exists in two projects
    (``hindsight`` and ``hindsight-prod``) and must not be confused.
    """
    args = ["docker", "compose"]
    if env_file is not None and Path(env_file).is_file():
        args += ["--env-file", str(env_file)]
    args += ["-f", str(compose_file), "-p", project_name]
    return args + command


def resolve_service_container(compose_file: Path, project_name: str, service: str,
                              env_file: Optional[Path] = None,
                              timeout: int = 60) -> ResolvedContainer:
    """Resolve one Compose service to exactly one running container.

    Raises ``ContainerResolutionError`` when the service is unknown, down,
    or scaled to more than one container: a backup/restore must never guess
    which container it is about to dump, migrate or wipe.
    """
    compose_file = Path(compose_file)
    args = compose_args(compose_file, project_name, ["ps", "-q", service], env_file)
    try:
        result = subprocess.run(
            args,
            cwd=str(compose_file.parent),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ContainerResolutionError(
            f"could not run `{' '.join(args)}`: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:300]
        raise ContainerResolutionError(
            f"docker compose ps failed for service {service!r} "
            f"(project {project_name!r}): {detail}")
    ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not ids:
        raise ContainerResolutionError(
            f"no running container for compose service {service!r} in project "
            f"{project_name!r}; refusing to guess a container name")
    if len(ids) > 1:
        raise ContainerResolutionError(
            f"compose service {service!r} in project {project_name!r} resolves to "
            f"{len(ids)} containers ({', '.join(ids)}); refusing to guess which one to use")
    return ResolvedContainer(service=service, container_id=ids[0],
                             name=_container_name(ids[0]))


def _container_name(container_id: str) -> Optional[str]:
    """Best-effort container name; the container id stays authoritative."""
    try:
        result = subprocess.run(
            ["docker", "inspect", "--format", "{{.Name}}", container_id],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    name = result.stdout.strip().lstrip("/")
    return name or None


__all__ = [
    "API_SERVICE",
    "DB_SERVICE",
    "ContainerResolutionError",
    "ResolvedContainer",
    "compose_args",
    "resolve_service_container",
]
