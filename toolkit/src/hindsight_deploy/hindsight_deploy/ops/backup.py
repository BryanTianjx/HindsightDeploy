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
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

ARTIFACT_NAME = "hindsight-backup.zip"
CHECKSUM_SUFFIX = ".sha256"
MANIFEST_NAME = "manifest.json"
BACKUP_VERSION = "1.0"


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

    def to_dict(self) -> Dict[str, Any]:
        return {
            "directory": str(self.directory),
            "artifact": str(self.artifact),
            "size_bytes": self.artifact.stat().st_size if self.artifact.exists() else 0,
            "checksum": self.checksum,
            "manifest": self.manifest,
            "restore_verified": bool(self.manifest.get("restore_verified", False)),
        }


class DatabaseAdapter:
    """Resolves how to reach the database for a deployment mode.

    No container name or PostgreSQL path is hard-coded: the container is
    discovered from the compose project, and ``pg_dump`` is located inside
    the container at runtime.
    """

    def __init__(self, mode: str = "basic", compose_file: Optional[Path] = None,
                 env_file: Optional[Path] = None) -> None:
        self.mode = mode
        self.compose_file = compose_file
        self.env_file = env_file

    # ── container discovery ──────────────────────────────────────────────
    def container_name(self) -> str:
        """Resolve the running Hindsight container for this mode."""
        default = "hindsight-prod-app" if self.mode == "production" else "hindsight-app"
        try:
            result = subprocess.run(
                ["docker", "ps", "--filter", "name=hindsight", "--format", "{{.Names}}"],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return default
        if result.returncode != 0:
            return default
        names = [n.strip() for n in result.stdout.splitlines() if n.strip()]
        if self.mode == "production":
            matches = [n for n in names if "prod" in n]
        else:
            matches = [n for n in names if "prod" not in n]
        return matches[0] if matches else default

    # ── dump command ─────────────────────────────────────────────────────
    def pg_dump_command(self) -> List[str]:
        """Return the argv for a compressed dump, or raise if unavailable."""
        container = self.container_name()
        if self.mode == "production":
            if not self.compose_file:
                raise RuntimeError("production mode needs a compose file to reach the db service")
            env_flag = ["--env-file", str(self.env_file)] if self.env_file and self.env_file.is_file() else []
            return ["docker", "compose", *env_flag, "-f", str(self.compose_file),
                    "exec", "-T", "db", "pg_dump", "-U", "hindsight", "-d", "hindsight", "-Fc"]
        # Basic: embedded pg0 inside the Hindsight container. Locate pg_dump
        # at runtime instead of pinning an installation version directory.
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
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""


class BackupManager:
    """Creates backups and manages the resulting artifacts."""

    def __init__(self, output_dir: Optional[Path] = None, mode: str = "basic",
                 compose_file: Optional[Path] = None, env_file: Optional[Path] = None) -> None:
        self.output_dir = Path(output_dir) if output_dir else Path.home() / ".hindsight" / "backups"
        self.mode = mode
        self.adapter = DatabaseAdapter(mode, compose_file, env_file)

    # ── creation ─────────────────────────────────────────────────────────
    def create(self, label: Optional[str] = None) -> BackupArtifact:
        """Create a backup artifact and return it."""
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        # The output root holds full database dumps: keep it private too.
        self.ensure_directory(self.output_dir)
        directory = self.ensure_directory(self.output_dir / (label or stamp))
        artifact_path = directory / ARTIFACT_NAME
        method = "pg_dump"

        # Prefer the upstream-managed backup: schema-aware and layout-independent.
        container = self.adapter.container_name()
        upstream_ok = False
        try:
            upstream_ok = subprocess.run(
                ["docker", "exec", "-i", container, "hindsight-admin", "backup", "/tmp/hs-backup.zip"],
                capture_output=True, text=True, timeout=1800,
            ).returncode == 0
        except (OSError, subprocess.SubprocessError):
            upstream_ok = False

        if upstream_ok:
            method = "hindsight-admin backup"
            copied = subprocess.run(
                ["docker", "cp", f"{container}:/tmp/hs-backup.zip", str(artifact_path)],
                capture_output=True, text=True, timeout=1800,
            )
            subprocess.run(["docker", "exec", container, "rm", "-f", "/tmp/hs-backup.zip"],
                           capture_output=True, timeout=60)
            if copied.returncode != 0:
                raise RuntimeError(f"docker cp failed: {copied.stderr.strip()[:300]}")
        else:
            dump = self.adapter.pg_dump_command()
            with self._open_secure(artifact_path) as out:
                result = subprocess.run(dump, stdout=out, stderr=subprocess.PIPE, timeout=3600)
            if result.returncode != 0:
                artifact_path.unlink(missing_ok=True)
                raise RuntimeError(
                    "pg_dump failed: " + result.stderr.decode(errors="replace")[:400]
                )

        if not artifact_path.exists() or artifact_path.stat().st_size == 0:
            raise RuntimeError("backup produced an empty artifact")

        checksum = self.write_checksum(artifact_path)
        manifest = self.write_manifest(directory, artifact_path, checksum, method, container)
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
                       method: str, container: str) -> Dict[str, Any]:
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
        path = directory / MANIFEST_NAME
        path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        self._chmod(path, 0o600)
        return manifest

    # ── listing / inspection ─────────────────────────────────────────────
    def list_backups(self) -> List[BackupArtifact]:
        """All known backups, newest first."""
        if not self.output_dir.is_dir():
            return []
        found: List[BackupArtifact] = []
        for directory in sorted(self.output_dir.iterdir(), reverse=True):
            if not directory.is_dir():
                continue
            artifacts = sorted(directory.glob("*.zip")) + sorted(directory.glob("*.dump"))
            if not artifacts:
                continue
            artifact = artifacts[0]
            manifest: Dict[str, Any] = {}
            manifest_path = directory / MANIFEST_NAME
            if manifest_path.is_file():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    manifest = {}
            checksum = None
            sidecar = Path(str(artifact) + CHECKSUM_SUFFIX)
            if sidecar.is_file():
                checksum = sidecar.read_text(encoding="utf-8").split()[0]
            found.append(BackupArtifact(directory=directory, artifact=artifact,
                                       checksum=checksum, manifest=manifest))
        return found

    def inspect(self, target: Path) -> Dict[str, Any]:
        """Describe one backup artifact and its manifest."""
        directory = target if target.is_dir() else target.parent
        artifacts = sorted(directory.glob("*.zip")) + sorted(directory.glob("*.dump"))
        if not artifacts:
            raise FileNotFoundError(f"no backup artifact in {directory}")
        artifact = artifacts[0]
        manifest: Dict[str, Any] = {}
        manifest_path = directory / MANIFEST_NAME
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        sidecar = Path(str(artifact) + CHECKSUM_SUFFIX)
        checksum = sidecar.read_text(encoding="utf-8").split()[0] if sidecar.is_file() else None
        return {
            "artifact": str(artifact),
            "size_bytes": artifact.stat().st_size,
            "checksum_recorded": checksum,
            "manifest": manifest,
        }

    # ── retention ────────────────────────────────────────────────────────
    def apply_retention(self, keep: int) -> Dict[str, Any]:
        """Delete all but the newest *keep* backups. Never touches the newest."""
        if keep < 1:
            raise ValueError("keep must be >= 1 (refusing to delete every backup)")
        backups = self.list_backups()
        removed: List[str] = []
        for backup in backups[keep:]:
            shutil.rmtree(backup.directory, ignore_errors=True)
            removed.append(str(backup.directory))
        return {"kept": min(len(backups), keep), "removed": removed,
                "total_before": len(backups)}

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
    "BackupManager",
    "BackupArtifact",
    "DatabaseAdapter",
    "ARTIFACT_NAME",
    "MANIFEST_NAME",
]
