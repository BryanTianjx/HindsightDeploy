"""Restore Manager: integrity verification and recovery evidence.

The audit's sharpest data-reliability finding: the project could create a
backup but had no restore path at all, and a SHA-256 only proves the file is
intact — not that it can be restored. This module adds:

* ``verify``    checksum + manifest validation,
* ``restore``   restore into a target (production or a throwaway drill
  container), with the schema migration step the upstream restore path
  requires,
* ``drill``     restore into a disposable container and query the restored
  database, producing machine-readable recovery evidence.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..memory.api_client import HindsightAPIError

DRILL_IMAGE_DEFAULT = "ghcr.io/vectorize-io/hindsight:1.3.0"


class RestoreError(RuntimeError):
    pass


class RestoreManager:
    """Verifies and restores Hindsight backup artifacts."""

    def __init__(self, mode: str = "basic") -> None:
        self.mode = mode

    # ── helpers ──────────────────────────────────────────────────────────
    @staticmethod
    def _artifact_of(target: Path) -> Path:
        if target.is_dir():
            artifacts = sorted(target.glob("*.zip")) + sorted(target.glob("*.dump"))
            if not artifacts:
                raise RestoreError(f"no backup artifact found in {target}")
            return artifacts[0]
        if not target.is_file():
            raise RestoreError(f"backup artifact not found: {target}")
        return target

    @staticmethod
    def _checksum_of(artifact: Path) -> str:
        digest = hashlib.sha256()
        with artifact.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _container(self) -> str:
        default = "hindsight-prod-app" if self.mode == "production" else "hindsight-app"
        try:
            result = subprocess.run(
                ["docker", "ps", "--filter", "name=hindsight", "--format", "{{.Names}}"],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return default
        names = [n.strip() for n in result.stdout.splitlines() if n.strip()]
        if not names:
            return default
        matches = [n for n in names if ("prod" in n) == (self.mode == "production")]
        return matches[0] if matches else default

    # ── verification ─────────────────────────────────────────────────────
    def verify(self, target: Path) -> Dict[str, Any]:
        """Validate checksum and manifest of a backup artifact."""
        artifact = self._artifact_of(target)
        directory = artifact.parent
        sidecar = Path(str(artifact) + ".sha256")
        result: Dict[str, Any] = {
            "artifact": str(artifact),
            "size_bytes": artifact.stat().st_size,
            "checksum_ok": False,
            "manifest_ok": False,
            "restore_verified": False,
        }
        if sidecar.is_file():
            expected = sidecar.read_text(encoding="utf-8").split()[0]
            actual = self._checksum_of(artifact)
            result["checksum_ok"] = expected == actual
            result["checksum_recorded"] = expected
            result["checksum_actual"] = actual
        else:
            result["checksum_error"] = "no .sha256 sidecar"
        manifest_path = directory / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                result["manifest_ok"] = True
                result["manifest"] = manifest
                result["restore_verified"] = bool(manifest.get("restore_verified", False))
            except json.JSONDecodeError as exc:
                result["manifest_error"] = str(exc)
        else:
            result["manifest_error"] = "no manifest.json"
        return result

    # ── restore ──────────────────────────────────────────────────────────
    def restore(self, target: Path, container: Optional[str] = None,
                yes: bool = False) -> Dict[str, Any]:
        """Restore into a running Hindsight container (destructive)."""
        artifact = self._artifact_of(target)
        verification = self.verify(target)
        if not verification.get("checksum_ok"):
            raise RestoreError(
                f"refusing to restore: checksum verification failed for {artifact}"
            )
        container = container or self._container()
        # The upstream restore path truncates and re-inserts rows but does not
        # create the schema; the target must already be migrated.
        self._run_migration(container)
        command = ["docker", "cp", str(artifact), f"{container}:/tmp/hindsight-restore.zip"]
        subprocess.run(command, check=True, capture_output=True, timeout=1800)
        restore_cmd = ["docker", "exec", "-i", container, "hindsight-admin",
                       "restore", "/tmp/hindsight-restore.zip"]
        if yes:
            restore_cmd.append("--yes")
        result = subprocess.run(restore_cmd, capture_output=True, text=True, timeout=3600)
        subprocess.run(["docker", "exec", container, "rm", "-f", "/tmp/hindsight-restore.zip"],
                       capture_output=True, timeout=60)
        if result.returncode != 0:
            raise RestoreError(
                "restore failed: " + (result.stderr or result.stdout)[-500:]
            )
        return {
            "artifact": str(artifact),
            "container": container,
            "restored": True,
            "output": (result.stdout or "").strip()[-500:],
        }

    def _run_migration(self, container: str) -> None:
        result = subprocess.run(
            ["docker", "exec", "-i", container, "hindsight-admin", "run-db-migration"],
            capture_output=True, text=True, timeout=1800,
        )
        if result.returncode != 0:
            raise RestoreError(
                "migration failed before restore: " + (result.stderr or result.stdout)[-400:]
            )

    # ── recovery drill ───────────────────────────────────────────────────
    def drill(self, target: Path, container_name: str = "hindsight-restore-drill",
              image: str = DRILL_IMAGE_DEFAULT, keep: bool = False) -> Dict[str, Any]:
        """Restore into a disposable container and prove the data is readable.

        The production instance is never touched: the drill uses a throwaway
        container with its own storage.
        """
        artifact = self._artifact_of(target)
        verification = self.verify(target)
        if not verification.get("checksum_ok"):
            raise RestoreError(
                f"refusing drill: checksum verification failed for {artifact}"
            )
        if subprocess.run(["docker", "inspect", container_name],
                          capture_output=True).returncode == 0:
            raise RestoreError(f"container {container_name} already exists")

        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        report: Dict[str, Any] = {
            "report_version": "1.0",
            "artifact": str(artifact),
            "started_at": started,
            "container": container_name,
            "image": image,
            "checksum_ok": True,
            "restore_verified": False,
        }
        try:
            subprocess.run(
                ["docker", "run", "-d", "--name", container_name,
                 "--entrypoint", "sleep", image, "infinity"],
                check=True, capture_output=True, timeout=300,
            )
            subprocess.run(["docker", "cp", str(artifact),
                            f"{container_name}:/tmp/hindsight-restore.zip"],
                           check=True, capture_output=True, timeout=1800)
            # Migrations first: the upstream restore path truncates tables and
            # fails with "relation ... does not exist" on an unmigrated schema.
            migration = subprocess.run(
                ["docker", "exec", "-i", container_name, "hindsight-admin", "run-db-migration"],
                capture_output=True, text=True, timeout=1800,
            )
            report["migration_ok"] = migration.returncode == 0
            if migration.returncode != 0:
                report["error"] = (migration.stderr or migration.stdout)[-400:]
                return report
            restore = subprocess.run(
                ["docker", "exec", "-i", container_name, "hindsight-admin",
                 "restore", "/tmp/hindsight-restore.zip", "--yes"],
                capture_output=True, text=True, timeout=3600,
            )
            report["restore_ok"] = restore.returncode == 0
            if restore.returncode != 0:
                report["error"] = (restore.stderr or restore.stdout)[-400:]
                return report
            # Prove the restored database is queryable, not merely "restored".
            # psql is not on PATH in the image, and the embedded pg0 instance
            # does not expose POSTGRES_PASSWORD, so use the absolute path and
            # the pg0 default password.
            query = subprocess.run(
                ["docker", "exec", container_name, "bash", "-lc",
                 "PGPASSWORD=${PGPASSWORD:-hindsight} "
                 "$(ls /home/hindsight/.pg0/installation/*/bin/psql | sort -V | tail -1) "
                 "-h 127.0.0.1 -U hindsight -d hindsight -tAc 'select count(*) from banks'"],
                capture_output=True, text=True, timeout=300,
            )
            banks = query.stdout.strip()
            report["banks_restored"] = banks
            report["restore_verified"] = query.returncode == 0 and banks.isdigit()
        except (OSError, subprocess.SubprocessError) as exc:
            report["error"] = str(exc)
        finally:
            if not keep:
                subprocess.run(["docker", "rm", "-f", container_name],
                               capture_output=True, timeout=300)
        report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return report

    def write_report(self, report: Dict[str, Any], target: Path) -> Path:
        """Persist a recovery report next to the artifact and mark the manifest."""
        artifact = self._artifact_of(target)
        report_path = Path(str(artifact) + ".restore-report.json")
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                               encoding="utf-8")
        try:
            os.chmod(report_path, 0o600)
        except OSError:
            pass
        if report.get("restore_verified"):
            manifest_path = artifact.parent / "manifest.json"
            if manifest_path.is_file():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    manifest["restore_verified"] = True
                    manifest["restore_verified_at"] = report.get("finished_at")
                    manifest_path.write_text(
                        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
                    try:
                        os.chmod(manifest_path, 0o600)
                    except OSError:
                        pass
                except json.JSONDecodeError:
                    pass
        return report_path


__all__ = ["RestoreManager", "RestoreError"]
