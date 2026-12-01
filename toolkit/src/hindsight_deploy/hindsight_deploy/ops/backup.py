"""Backup Manager and Artifact Manager.

The audit found that the old ``hindsight-deploy backup`` command hard-coded a
container name and an internal PostgreSQL installation directory, so a
version bump or rename broke it. This module replaces that with:

* a **Database Adapter** that resolves the container and the database access
  path at runtime, and
* an **Artifact Manager** that writes the backup next to a checksum and a
  manifest, with explicit permissions.

The actual dump is produced by the upstream-managed interface
(``hindsight-admin backup``), which is schema-aware and independent of the
container layout; ``pg_dump`` is only a fallback.

Reliability rules enforced here:

* Containers are resolved through the **Compose service** of a **named
  project** (``ops.compose``), never through a ``docker ps --filter name=``
  substring match — the llama.cpp sidecar must never be a data target.
* A backup directory holds exactly **one** artifact, and the manifest must
  name that artifact. Ambiguity is an error, never a silent "take the
  first".
* Backup ids are **UUIDs** (with an optional readable label prefix), and an
  existing backup directory is never overwritten.
* Retention never deletes a backup whose manifest says ``restore_verified``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..app import get_compose_file, get_project_name
from .compose import (
    API_SERVICE,
    DB_SERVICE,
    ContainerResolutionError,
    ResolvedContainer,
    compose_args,
    resolve_service_container,
)

ARTIFACT_NAME = "hindsight-backup.zip"
CHECKSUM_SUFFIX = ".sha256"
MANIFEST_NAME = "manifest.json"
BACKUP_VERSION = "1.0"
# Backup manifests this tool knows how to read.
SUPPORTED_BACKUP_VERSIONS: Tuple[str, ...] = (BACKUP_VERSION,)
# A backup directory may hold exactly one of these.
ARTIFACT_PATTERNS: Tuple[str, ...] = ("*.zip", "*.dump")


class BackupError(RuntimeError):
    """Raised when a directory is not a single, trustworthy backup."""


@dataclass
class BackupArtifact:
    """One backup on disk."""

    directory: Path
    artifact: Path
    checksum: Optional[str] = None
    manifest: Dict[str, Any] = field(default_factory=dict)

    @property
    def manifest_path(self) -> Path:
        return self.directory / MANIFEST_NAME

    @property
    def checksum_path(self) -> Path:
        return Path(str(self.artifact) + CHECKSUM_SUFFIX)

    @property
    def restore_verified(self) -> bool:
        """True when a recovery drill has proven this backup restorable."""
        return bool(self.manifest.get("restore_verified", False))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "directory": str(self.directory),
            "artifact": str(self.artifact),
            "size_bytes": self.artifact.stat().st_size if self.artifact.exists() else 0,
            "checksum": self.checksum,
            "manifest": self.manifest,
            "restore_verified": self.restore_verified,
        }


class DatabaseAdapter:
    """Resolves how to reach the database for a deployment mode.

    No container name or PostgreSQL path is hard-coded: the container is
    discovered from the compose project, and ``pg_dump`` is located inside
    the container at runtime.

    Discovery is fail-closed: if the compose service cannot be resolved to
    exactly one container, a ``ContainerResolutionError`` is raised instead
    of falling back to a guessed name (which could be the llama sidecar).
    """

    def __init__(self, mode: str = "basic", compose_file: Optional[Path] = None,
                 env_file: Optional[Path] = None,
                 project_name: Optional[str] = None) -> None:
        self.mode = mode
        self.compose_file = Path(compose_file) if compose_file else get_compose_file(mode)
        self.env_file = Path(env_file) if env_file else None
        self.project_name = project_name or get_project_name(mode)

    # ── container discovery ──────────────────────────────────────────────
    def api_container(self) -> ResolvedContainer:
        """Resolve the Hindsight API container of this compose project."""
        return resolve_service_container(
            self.compose_file, self.project_name, API_SERVICE, self.env_file)

    def db_container(self) -> ResolvedContainer:
        """Resolve the PostgreSQL container (production profile)."""
        return resolve_service_container(
            self.compose_file, self.project_name, DB_SERVICE, self.env_file)

    def container_name(self) -> str:
        """Resolve the running Hindsight API container for this mode."""
        return self.api_container().handle

    # ── dump command ─────────────────────────────────────────────────────
    def pg_dump_command(self, container: Optional[str] = None) -> List[str]:
        """Return the argv for a compressed dump, or raise if unavailable."""
        if self.mode == "production":
            # Fail closed: the db service must resolve to exactly one
            # container before we shell out to it.
            self.db_container()
            return compose_args(
                self.compose_file, self.project_name,
                ["exec", "-T", DB_SERVICE, "pg_dump", "-U", "hindsight",
                 "-d", "hindsight", "-Fc"],
                self.env_file)
        # Basic: embedded pg0 inside the Hindsight container. Locate pg_dump
        # at runtime instead of pinning an installation version directory.
        container = container or self.container_name()
        pg_bin = self._locate_pg_dump(container)
        if not pg_bin:
            raise RuntimeError(f"could not locate pg_dump inside container {container}")
        return ["docker", "exec", container, "bash", "-lc",
                f"PGPASSWORD=${{POSTGRES_PASSWORD:-hindsight}} '{pg_bin}' "
                "-U hindsight -h 127.0.0.1 -d hindsight -Fc"]

    def _locate_pg_dump(self, container: str) -> str:
        try:
            result = subprocess.run(
                ["docker", "exec", container, "bash", "-lc",
                 "ls -d /home/hindsight/.pg0/installation/*/bin/pg_dump 2>/dev/null | sort -V | tail -1"],
                capture_output=True, text=True, timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""


class BackupManager:
    """Creates backups and manages the resulting artifacts."""

    def __init__(self, output_dir: Optional[Path] = None, mode: str = "basic",
                 compose_file: Optional[Path] = None, env_file: Optional[Path] = None,
                 project_name: Optional[str] = None) -> None:
        self.output_dir = Path(output_dir) if output_dir else Path.home() / ".hindsight" / "backups"
        self.mode = mode
        self.adapter = DatabaseAdapter(mode, compose_file, env_file, project_name)

    # ── creation ─────────────────────────────────────────────────────────
    @staticmethod
    def new_backup_id(label: Optional[str] = None) -> str:
        """Return a unique backup id: readable label prefix + UUID.

        The UUID makes collisions impossible, so a backup can never land in
        a directory that already holds one (a second timestamp-stamped
        backup used to overwrite the first).
        """
        token = uuid.uuid4().hex
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", label or "").strip("-._")
        return f"{slug}-{token}" if slug else token

    def create(self, label: Optional[str] = None) -> BackupArtifact:
        """Create a backup artifact and return it."""
        backup_id = self.new_backup_id(label)
        # The output root holds full database dumps: keep it private too.
        self.ensure_directory(self.output_dir)
        directory = self.output_dir / backup_id
        # mkdir(exist_ok=False) is atomic: a backup can never land in a
        # directory that already holds one, even under a concurrent run.
        try:
            directory.mkdir(parents=False, exist_ok=False)
        except FileExistsError as exc:
            raise RuntimeError(
                f"refusing to overwrite an existing backup directory: {directory}") from exc
        self._chmod(directory, 0o700)
        artifact_path = directory / ARTIFACT_NAME
        method = "pg_dump"

        # Prefer the upstream-managed backup: schema-aware and layout-independent.
        resolved = self.adapter.api_container()
        container = resolved.handle
        upstream_ok = False
        try:
            upstream_ok = subprocess.run(
                ["docker", "exec", "-i", container, "hindsight-admin", "backup", "/tmp/hs-backup.zip"],
                capture_output=True, text=True, timeout=1800, check=False,
            ).returncode == 0
        except (OSError, subprocess.SubprocessError):
            upstream_ok = False

        if upstream_ok:
            method = "hindsight-admin backup"
            copied = subprocess.run(
                ["docker", "cp", f"{container}:/tmp/hs-backup.zip", str(artifact_path)],
                capture_output=True, text=True, timeout=1800, check=False,
            )
            subprocess.run(["docker", "exec", container, "rm", "-f", "/tmp/hs-backup.zip"],
                           capture_output=True, timeout=60, check=False)
            if copied.returncode != 0:
                raise RuntimeError(f"docker cp failed: {copied.stderr.strip()[:300]}")
        else:
            dump = self.adapter.pg_dump_command(container)
            with self._open_secure(artifact_path) as out:
                result = subprocess.run(dump, stdout=out, stderr=subprocess.PIPE,
                                        timeout=3600, check=False)
            if result.returncode != 0:
                artifact_path.unlink(missing_ok=True)
                raise RuntimeError(
                    "pg_dump failed: " + result.stderr.decode(errors="replace")[:400]
                )

        if not artifact_path.exists() or artifact_path.stat().st_size == 0:
            raise RuntimeError("backup produced an empty artifact")

        checksum = self.write_checksum(artifact_path)
        manifest = self.write_manifest(directory, artifact_path, checksum, method,
                                       resolved.display, backup_id=backup_id)
        return BackupArtifact(directory=directory, artifact=artifact_path,
                              checksum=checksum, manifest=manifest)

    # ── artifact management ──────────────────────────────────────────────
    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    @classmethod
    def ensure_directory(cls, path: Path) -> Path:
        """Create a private directory (0700) for backup artifacts.

        Also tightens an existing directory: a backup root created earlier
        with a wider mode must not keep exposing full database dumps.
        """
        path.mkdir(parents=True, exist_ok=True)
        cls._chmod(path, 0o700)
        return path

    @classmethod
    def _open_secure(cls, path: Path):
        """Open a file for writing with 0600 from the start (never umask)."""
        return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")

    @staticmethod
    def write_checksum(artifact_path: Path) -> str:
        digest = hashlib.sha256()
        with artifact_path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        checksum = digest.hexdigest()
        sidecar = Path(str(artifact_path) + CHECKSUM_SUFFIX)
        sidecar.write_text(f"{checksum}  {artifact_path.name}\n", encoding="utf-8")
        BackupManager._chmod(sidecar, 0o600)
        # The artifact itself holds the full database dump: keep it private.
        BackupManager._chmod(artifact_path, 0o600)
        return checksum

    def write_manifest(self, directory: Path, artifact_path: Path, checksum: str,
                       method: str, container: str,
                       backup_id: Optional[str] = None) -> Dict[str, Any]:
        manifest: Dict[str, Any] = {
            "backup_version": BACKUP_VERSION,
            "deployment_mode": self.mode,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "backup_method": method,
            "container": container,
            "artifact": artifact_path.name,
            "backup_checksum": f"sha256:{checksum}",
            "size_bytes": artifact_path.stat().st_size,
            "restore_verified": False,
        }
        if backup_id:
            manifest["backup_id"] = backup_id
        path = directory / MANIFEST_NAME
        path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        self._chmod(path, 0o600)
        return manifest

    # ── listing / inspection ─────────────────────────────────────────────
    @staticmethod
    def artifacts_in(directory: Path) -> List[Path]:
        """Every artifact candidate in *directory* (sidecars excluded)."""
        found: List[Path] = []
        for pattern in ARTIFACT_PATTERNS:
            found.extend(directory.glob(pattern))
        return sorted(found)

    @staticmethod
    def read_manifest(directory: Path) -> Tuple[Dict[str, Any], Optional[str]]:
        """Return (manifest, error). An unreadable manifest yields ({}, error)."""
        manifest_path = directory / MANIFEST_NAME
        if not manifest_path.is_file():
            return {}, f"no {MANIFEST_NAME}"
        try:
            raw = manifest_path.read_text(encoding="utf-8")
        except OSError as exc:
            return {}, f"cannot read {MANIFEST_NAME}: {exc}"
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            return {}, f"{MANIFEST_NAME} is not valid JSON: {exc}"
        if not isinstance(data, dict):
            return {}, f"{MANIFEST_NAME} is not a JSON object"
        return data, None

    def _inspect_directory(self, directory: Path) -> Tuple[Optional[BackupArtifact], Optional[str]]:
        """Resolve one backup directory.

        Returns (backup, None) for a usable backup, (None, reason) when the
        directory is not a trustworthy backup, and (None, None) when it holds
        no artifact at all (not a backup directory).
        """
        artifacts = self.artifacts_in(directory)
        if not artifacts:
            return None, None
        if len(artifacts) > 1:
            names = ", ".join(a.name for a in artifacts)
            return None, (f"ambiguous backup directory: {len(artifacts)} artifacts "
                          f"({names}); refusing to pick one")
        artifact = artifacts[0]
        manifest, _ = self.read_manifest(directory)
        named = manifest.get("artifact")
        if named and named != artifact.name:
            return None, (f"{MANIFEST_NAME} names artifact {named!r} but the "
                          f"directory holds {artifact.name!r}")
        sidecar = Path(str(artifact) + CHECKSUM_SUFFIX)
        checksum = None
        if sidecar.is_file():
            parts = sidecar.read_text(encoding="utf-8").split()
            checksum = parts[0] if parts else None
        return BackupArtifact(directory=directory, artifact=artifact,
                              checksum=checksum, manifest=manifest), None

    def list_backups(self) -> List[BackupArtifact]:
        """All usable backups, newest first.

        A directory that does not hold exactly one artifact (or whose
        manifest names a different artifact) is not a backup: it is
        reported by :meth:`problems` instead of being silently reduced to
        its first artifact.
        """
        if not self.output_dir.is_dir():
            return []
        found: List[BackupArtifact] = []
        for directory in sorted(self.output_dir.iterdir()):
            if not directory.is_dir():
                continue
            backup, reason = self._inspect_directory(directory)
            if backup is not None and reason is None:
                found.append(backup)
        found.sort(key=self._recency, reverse=True)
        return found

    def problems(self) -> List[Dict[str, str]]:
        """Directories that look like backups but are not usable ones."""
        if not self.output_dir.is_dir():
            return []
        reported: List[Dict[str, str]] = []
        for directory in sorted(self.output_dir.iterdir()):
            if not directory.is_dir():
                continue
            _, reason = self._inspect_directory(directory)
            if reason:
                reported.append({"directory": str(directory), "reason": reason})
        return reported

    @staticmethod
    def _recency(backup: BackupArtifact) -> Tuple[str, float, str]:
        """Sort key: manifest creation time, then mtime, then directory name.

        Backup ids are UUIDs, so the directory name no longer encodes the
        creation order.
        """
        created = str(backup.manifest.get("created_at", ""))
        try:
            mtime = backup.directory.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (created, mtime, backup.directory.name)

    def inspect(self, target: Path) -> Dict[str, Any]:
        """Describe one backup artifact and its manifest."""
        directory = target if target.is_dir() else target.parent
        backup, reason = self._inspect_directory(directory)
        if reason:
            raise BackupError(f"cannot inspect {directory}: {reason}")
        if backup is None:
            raise FileNotFoundError(f"no backup artifact in {directory}")
        artifact = backup.artifact
        return {
            "artifact": str(artifact),
            "size_bytes": artifact.stat().st_size,
            "checksum_recorded": backup.checksum,
            "manifest": backup.manifest,
        }

    # ── retention ────────────────────────────────────────────────────────
    def retention_plan(self, keep: int) -> Dict[str, Any]:
        """What :meth:`apply_retention` would do, without deleting anything.

        Backups whose manifest says ``restore_verified`` are protected: a
        backup that has proven it restores is a recovery point, not garbage.
        """
        if keep < 1:
            raise ValueError("keep must be >= 1 (refusing to delete every backup)")
        backups = self.list_backups()
        candidates = backups[keep:]
        protected = [b for b in candidates if b.restore_verified]
        removable = [b for b in candidates if not b.restore_verified]
        return {
            "total": len(backups),
            "keep": keep,
            "candidates": candidates,
            "removable": removable,
            "protected": protected,
        }

    def apply_retention(self, keep: int) -> Dict[str, Any]:
        """Delete all but the newest *keep* backups. Never touches the newest.

        Backups with ``restore_verified: true`` are never deleted, even when
        they fall outside the newest *keep*.
        """
        plan = self.retention_plan(keep)
        removed: List[str] = []
        for backup in plan["removable"]:
            shutil.rmtree(backup.directory, ignore_errors=True)
            removed.append(str(backup.directory))
        return {"kept": plan["total"] - len(removed), "removed": removed,
                "protected": [str(b.directory) for b in plan["protected"]],
                "total_before": plan["total"]}

    # ── export ───────────────────────────────────────────────────────────
    def export(self, target: Path, backup: Path) -> Path:
        """Copy one backup (artifact + checksum + manifest) to another location."""
        backup = backup if backup.is_dir() else backup.parent
        target.mkdir(parents=True, exist_ok=True)
        self._chmod(target, 0o700)
        copied = []
        for source in sorted(backup.iterdir()):
            if source.is_file():
                destination = target / source.name
                shutil.copy2(source, destination)
                self._chmod(destination, 0o600)
                copied.append(str(destination))
        return Path(copied[0]) if copied else target


__all__ = [
    "ARTIFACT_NAME",
    "BACKUP_VERSION",
    "BackupArtifact",
    "BackupError",
    "BackupManager",
    "ContainerResolutionError",
    "DatabaseAdapter",
    "MANIFEST_NAME",
    "SUPPORTED_BACKUP_VERSIONS",
]
