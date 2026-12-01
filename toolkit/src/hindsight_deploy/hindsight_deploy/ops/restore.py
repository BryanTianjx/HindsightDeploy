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

Reliability rules enforced here:

* A restore passes a **strict preflight gate**: exactly one artifact, a
  matching SHA-256 sidecar, a well-formed manifest, and a manifest whose
  artifact name, size, checksum, deployment mode and backup version all
  agree with the real file. Every failure names the failing check.
* The target container is resolved through the **Compose service** of a
  named project, so the llama.cpp sidecar can never be restored into.
* The schema migration is a database write: it only runs **after** the
  preflight gate passes **and** the caller has explicitly authorised it.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..app import get_compose_file, get_project_name
from .backup import (
    ARTIFACT_PATTERNS,
    MANIFEST_NAME,
    SUPPORTED_BACKUP_VERSIONS,
)
from .compose import (
    API_SERVICE,
    ContainerResolutionError,
    resolve_service_container,
)

DRILL_IMAGE_DEFAULT = "ghcr.io/vectorize-io/hindsight:1.3.0"
CHECKSUM_SUFFIX = ".sha256"


class RestoreError(RuntimeError):
    pass


class RestoreManager:
    """Verifies and restores Hindsight backup artifacts."""

    def __init__(self, mode: str = "basic",
                 compose_file: Optional[Path] = None,
                 env_file: Optional[Path] = None,
                 project_name: Optional[str] = None) -> None:
        self.mode = mode
        self.compose_file = Path(compose_file) if compose_file else get_compose_file(mode)
        self.env_file = Path(env_file) if env_file else None
        self.project_name = project_name or get_project_name(mode)

    # ── helpers ──────────────────────────────────────────────────────────
    @staticmethod
    def _artifact_of(target: Path) -> Path:
        """Resolve the one artifact of a backup directory.

        Ambiguity is an error: a directory holding two artifacts is not a
        backup, and silently restoring the first one is how the wrong data
        reaches the database.
        """
        if target.is_dir():
            artifacts = []
            for pattern in ARTIFACT_PATTERNS:
                artifacts.extend(target.glob(pattern))
            artifacts = sorted(artifacts)
            if not artifacts:
                raise RestoreError(f"no backup artifact found in {target}")
            if len(artifacts) > 1:
                names = ", ".join(a.name for a in artifacts)
                raise RestoreError(
                    f"refusing to restore: {target} holds {len(artifacts)} "
                    f"artifacts ({names}); a backup directory must hold exactly one"
                )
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
        """Resolve the Hindsight API container of this compose project.

        Fail-closed: an unresolvable service raises instead of falling
        back to a guessed container name (which could be the llama sidecar).
        """
        resolved = resolve_service_container(
            self.compose_file, self.project_name, API_SERVICE, self.env_file)
        return resolved.handle

    def _resolve_container(self) -> str:
        """Resolve the restore target, reporting failures as RestoreError."""
        try:
            return self._container()
        except ContainerResolutionError as exc:
            raise RestoreError(
                f"cannot resolve the restore target container: {exc}") from exc

    # ── verification ─────────────────────────────────────────────────────
    def verify(self, target: Path) -> Dict[str, Any]:
        """Validate checksum and manifest of a backup artifact.

        Reports every check separately; it never raises for a *failed*
        check (only for an unusable target), so it can be used to explain
        why the strict preflight gate would refuse.
        """
        artifact = self._artifact_of(target)
        directory = artifact.parent
        sidecar = Path(str(artifact) + CHECKSUM_SUFFIX)
        result: Dict[str, Any] = {
            "artifact": str(artifact),
            "size_bytes": artifact.stat().st_size,
            "checksum_ok": False,
            "manifest_ok": False,
            "restore_verified": False,
        }
        actual = self._checksum_of(artifact)
        result["checksum_actual"] = actual
        if sidecar.is_file():
            expected = sidecar.read_text(encoding="utf-8").split()[0]
            result["checksum_ok"] = expected == actual
            result["checksum_recorded"] = expected
        else:
            result["checksum_error"] = f"no {CHECKSUM_SUFFIX} sidecar"

        manifest_path = directory / MANIFEST_NAME
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                result["manifest_error"] = f"{MANIFEST_NAME} is not valid JSON: {exc}"
            except OSError as exc:
                result["manifest_error"] = f"cannot read {MANIFEST_NAME}: {exc}"
            else:
                if not isinstance(manifest, dict):
                    result["manifest_error"] = f"{MANIFEST_NAME} is not a JSON object"
                else:
                    result["manifest_ok"] = True
                    result["manifest"] = manifest
                    result["restore_verified"] = bool(manifest.get("restore_verified", False))
        else:
            result["manifest_error"] = f"no {MANIFEST_NAME}"
        return result

    # ── preflight gate ───────────────────────────────────────────────────
    def preflight(self, target: Path) -> Dict[str, Any]:
        """Run every restore gate and report each one.

        Returns a report with ``ok`` and a per-check breakdown. A failing
        check never raises here; :meth:`require_valid_backup` turns the
        report into an error.
        """
        artifact = self._artifact_of(target)
        directory = artifact.parent
        checks: Dict[str, Dict[str, Any]] = {}

        def record(name: str, ok: bool, detail: str) -> None:
            checks[name] = {"ok": bool(ok), "detail": detail}

        # 1. the artifact is present and unique in its directory
        siblings: List[Path] = []
        for pattern in ARTIFACT_PATTERNS:
            siblings.extend(directory.glob(pattern))
        siblings = sorted(siblings)
        unique = len(siblings) == 1
        record("artifact_unique", unique,
               "exactly one artifact in the backup directory"
               if unique else
               f"{len(siblings)} artifacts in the backup directory "
               f"({', '.join(a.name for a in siblings)})")

        # 2. SHA-256 sidecar agrees with the file
        sidecar = Path(str(artifact) + CHECKSUM_SUFFIX)
        actual = self._checksum_of(artifact)
        if not sidecar.is_file():
            record("checksum", False, f"no {CHECKSUM_SUFFIX} sidecar next to the artifact")
        else:
            expected = sidecar.read_text(encoding="utf-8").split()[0]
            record("checksum", expected == actual,
                   "sha256 matches the sidecar" if expected == actual else
                   f"sha256 mismatch: sidecar {expected}, file {actual}")

        # 3. manifest exists and is a JSON object
        manifest_path = directory / MANIFEST_NAME
        manifest: Dict[str, Any] = {}
        manifest_ok = False
        if not manifest_path.is_file():
            record("manifest", False, f"no {MANIFEST_NAME} in the backup directory")
        else:
            try:
                raw = manifest_path.read_text(encoding="utf-8")
            except OSError as exc:
                record("manifest", False, f"cannot read {MANIFEST_NAME}: {exc}")
            else:
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    record("manifest", False, f"{MANIFEST_NAME} is not valid JSON: {exc}")
                else:
                    if not isinstance(parsed, dict):
                        record("manifest", False, f"{MANIFEST_NAME} is not a JSON object")
                    else:
                        manifest = parsed
                        manifest_ok = True
                        record("manifest", True, f"{MANIFEST_NAME} parsed")

        if manifest_ok:
            size = artifact.stat().st_size

            # 4a. the manifest names this exact artifact
            named = manifest.get("artifact")
            if not named:
                record("manifest_artifact", False, f"{MANIFEST_NAME} has no 'artifact' field")
            else:
                record("manifest_artifact", named == artifact.name,
                       "manifest names this artifact" if named == artifact.name else
                       f"manifest names artifact {named!r} but the directory holds "
                       f"{artifact.name!r}")

            # 4b. the recorded size matches the file
            recorded_size = manifest.get("size_bytes")
            if recorded_size is None:
                record("manifest_size", False, f"{MANIFEST_NAME} has no 'size_bytes' field")
            else:
                record("manifest_size", recorded_size == size,
                       "manifest size matches the artifact" if recorded_size == size else
                       f"manifest size {recorded_size} != artifact size {size}")

            # 4c. the recorded checksum matches the file
            recorded_checksum = manifest.get("backup_checksum")
            if not recorded_checksum:
                record("manifest_checksum", False,
                       f"{MANIFEST_NAME} has no 'backup_checksum' field")
            else:
                expected = str(recorded_checksum)
                if expected.startswith("sha256:"):
                    expected = expected[len("sha256:"):]
                record("manifest_checksum", expected == actual,
                       "manifest checksum matches the artifact" if expected == actual else
                       f"manifest checksum {expected} != artifact sha256 {actual}")

            # 5. the backup was taken in the deployment mode we are restoring into
            recorded_mode = manifest.get("deployment_mode")
            if not recorded_mode:
                record("deployment_mode", False,
                       f"{MANIFEST_NAME} has no 'deployment_mode' field")
            else:
                record("deployment_mode", recorded_mode == self.mode,
                       "deployment mode matches the target" if recorded_mode == self.mode else
                       f"backup was taken in mode {recorded_mode!r}, target mode is {self.mode!r}")

            # 6. the backup format version is one we support
            version = manifest.get("backup_version")
            if version is None:
                record("backup_version", False, f"{MANIFEST_NAME} has no 'backup_version' field")
            else:
                record("backup_version", version in SUPPORTED_BACKUP_VERSIONS,
                       f"backup version {version} is supported"
                       if version in SUPPORTED_BACKUP_VERSIONS else
                       f"unsupported backup version {version!r} "
                       f"(supported: {', '.join(SUPPORTED_BACKUP_VERSIONS)})")

        failed = [name for name, check in checks.items() if not check["ok"]]
        return {
            "ok": not failed,
            "artifact": str(artifact),
            "checks": checks,
            "failed": failed,
            "manifest": manifest,
        }

    def require_valid_backup(self, target: Path) -> Dict[str, Any]:
        """Run the preflight gate and refuse the backup if anything failed."""
        report = self.preflight(target)
        if report["ok"]:
            return report
        detail = "; ".join(
            f"{name}: {report['checks'][name]['detail']}" for name in report["failed"])
        raise RestoreError(
            f"refusing to restore: preflight checks failed for {report['artifact']} "
            f"-> {detail}")

    # ── restore ──────────────────────────────────────────────────────────
    def restore(self, target: Path, container: Optional[str] = None,
                yes: bool = False, authorized: bool = False) -> Dict[str, Any]:
        """Restore into a running Hindsight container (destructive).

        The preflight gate always runs first. The schema migration is a
        database write, so it only runs when ``authorized`` is True: an
        unauthorised call validates the backup, reports what is pending and
        refuses, without touching the target.
        """
        report = self.require_valid_backup(target)
        artifact = Path(report["artifact"])

        if not authorized:
            pending = [
                f"restore {artifact} into container "
                f"{container or 'the resolved ' + API_SERVICE + ' service'} "
                f"(mode={self.mode})",
                "run hindsight-admin run-db-migration on the target (schema write)",
                "copy the artifact and run hindsight-admin restore (destroys target data)",
            ]
            raise RestoreError(
                "refusing to restore: not authorized. Pending actions: "
                + "; ".join(pending) + ". Pass authorized=True once the operator "
                "has approved the destructive restore.")

        container = container or self._resolve_container()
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
            "preflight": {"ok": True, "failed": []},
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
        container with its own storage. The same preflight gate applies, so
        a drill can never "prove" a backup that a real restore would refuse.
        """
        report = self.require_valid_backup(target)
        artifact = Path(report["artifact"])
        if subprocess.run(["docker", "inspect", container_name],
                          capture_output=True).returncode == 0:
            raise RestoreError(f"container {container_name} already exists")

        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        report_out: Dict[str, Any] = {
            "report_version": "1.0",
            "artifact": str(artifact),
            "started_at": started,
            "container": container_name,
            "image": image,
            "checksum_ok": True,
            "restore_verified": False,
            "preflight": {"ok": True, "failed": []},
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
            report_out["migration_ok"] = migration.returncode == 0
            if migration.returncode != 0:
                report_out["error"] = (migration.stderr or migration.stdout)[-400:]
                return report_out
            restore = subprocess.run(
                ["docker", "exec", "-i", container_name, "hindsight-admin",
                 "restore", "/tmp/hindsight-restore.zip", "--yes"],
                capture_output=True, text=True, timeout=3600,
            )
            report_out["restore_ok"] = restore.returncode == 0
            if restore.returncode != 0:
                report_out["error"] = (restore.stderr or restore.stdout)[-400:]
                return report_out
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
            report_out["banks_restored"] = banks
            report_out["restore_verified"] = query.returncode == 0 and banks.isdigit()
        except (OSError, subprocess.SubprocessError) as exc:
            report_out["error"] = str(exc)
        finally:
            if not keep:
                subprocess.run(["docker", "rm", "-f", container_name],
                               capture_output=True, timeout=300)
        report_out["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return report_out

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
            manifest_path = artifact.parent / MANIFEST_NAME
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


__all__ = ["ContainerResolutionError", "RestoreError", "RestoreManager"]
