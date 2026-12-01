"""Backup/restore gate tests: container discovery, restore preflight, uniqueness.

These cover the three reliability defects found in the backup/restore
subsystem:

* **P1-1** container discovery selected the wrong container (the llama.cpp
  sidecar matched the same ``docker ps --filter name=hindsight`` filter);
* **P1-2** the restore path only checked ``checksum_ok`` and ran the schema
  migration (a database write) before any authorisation;
* **P1-3** a backup directory could hold several artifacts and the code
  silently took the first one, and backup ids were second-resolution
  timestamps that could collide.

Every test mocks ``subprocess.run`` — no container is ever started.
"""
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from hindsight_deploy.ops import compose as compose_ops
from hindsight_deploy.ops.backup import (
    ARTIFACT_NAME,
    BACKUP_VERSION,
    BackupError,
    BackupManager,
    DatabaseAdapter,
)
from hindsight_deploy.ops.compose import ContainerResolutionError
from hindsight_deploy.ops.restore import RestoreError, RestoreManager


# ── helpers ───────────────────────────────────────────────────────────

class FakeCompleted:
    """Minimal stand-in for subprocess.CompletedProcess."""

    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_backup(directory: Path, *, mode: str = "basic", artifact: str = ARTIFACT_NAME,
                 payload: bytes = b"not-really-a-zip", manifest: dict | None = None,
                 write_manifest: bool = True, checksum: bool = True,
                 backup_version: str = BACKUP_VERSION) -> Path:
    """Create a backup directory with artifact, sidecar and manifest."""
    directory.mkdir(parents=True, exist_ok=True)
    artifact_path = directory / artifact
    artifact_path.write_bytes(payload)
    if checksum:
        digest = _sha256(artifact_path)
        artifact_path.with_name(artifact + ".sha256").write_text(
            f"{digest}  {artifact}\n", encoding="utf-8")
    if write_manifest:
        data = {
            "backup_version": backup_version,
            "deployment_mode": mode,
            "created_at": "2026-01-01T00:00:00Z",
            "backup_method": "test",
            "container": "hindsight-app",
            "artifact": artifact_path.name,
            "backup_checksum": f"sha256:{_sha256(artifact_path)}",
            "size_bytes": artifact_path.stat().st_size,
            "restore_verified": False,
        }
        if manifest:
            data.update(manifest)
        (directory / "manifest.json").write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return directory


# ── P1-1: compose-scoped container discovery ──────────────────────────

def test_container_discovery_uses_compose_service_not_name_filter(monkeypatch):
    """The llama sidecar must never be reachable as a data target."""
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if "ps" in args and "hindsight" in args:
            # `docker compose ps -q hindsight` -> exactly the API container.
            return FakeCompleted(stdout="c0ffee1234\n")
        if "inspect" in args:
            return FakeCompleted(stdout="/hindsight-app\n")
        return FakeCompleted(stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    adapter = DatabaseAdapter("basic", compose_file=Path("/tmp/hindsight.yaml"),
                              env_file=Path("/tmp/.env"), project_name="hindsight")
    assert adapter.container_name() == "c0ffee1234"

    # The lookup must go through `docker compose ... ps -q hindsight`, never
    # through a `docker ps --filter name=` substring match.
    assert calls, "no docker command was issued"
    for call in calls:
        assert not (call[:2] == ["docker", "ps"]), f"fell back to name filtering: {call}"
    compose_calls = [c for c in calls if c[:2] == ["docker", "compose"]]
    assert compose_calls, "no docker compose call was issued"
    lookup = compose_calls[0]
    assert lookup[-3:] == ["ps", "-q", "hindsight"], lookup
    assert "hindsight" in lookup, lookup


def test_container_discovery_fails_closed_when_multiple_containers(monkeypatch):
    """A scaled service is ambiguous: refuse instead of picking one."""
    def fake_run(args, **kwargs):
        if "ps" in args and args[-1] == "hindsight":
            return FakeCompleted(stdout="aaaa1111\nbbbb2222\n")
        return FakeCompleted(stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    adapter = DatabaseAdapter("basic", compose_file=Path("/tmp/hindsight.yaml"),
                              project_name="hindsight")
    with pytest.raises(ContainerResolutionError) as excinfo:
        adapter.container_name()
    assert "2 containers" in str(excinfo.value)


def test_container_discovery_fails_closed_when_no_container(monkeypatch):
    """No running container: raise, never fall back to a guessed name."""
    def fake_run(args, **kwargs):
        if "ps" in args:
            return FakeCompleted(stdout="")
        return FakeCompleted(stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    adapter = DatabaseAdapter("basic", compose_file=Path("/tmp/hindsight.yaml"),
                              project_name="hindsight")
    with pytest.raises(ContainerResolutionError) as excinfo:
        adapter.container_name()
    assert "no running container" in str(excinfo.value)


def test_restore_resolves_container_via_compose(monkeypatch):
    """The restore target is the compose `hindsight` service, not a guess."""
    seen = []

    def fake_run(args, **kwargs):
        seen.append(list(args))
        if "ps" in args and args[-1] == "hindsight":
            return FakeCompleted(stdout="api-container-id\n")
        if "inspect" in args:
            return FakeCompleted(stdout="/hindsight-app\n")
        return FakeCompleted(stdout="", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    manager = RestoreManager("basic", compose_file=Path("/tmp/hindsight.yaml"),
                              project_name="hindsight")
    assert manager._container() == "api-container-id"
    assert any(c[:2] == ["docker", "compose"] for c in seen)
    assert not any(c[:2] == ["docker", "ps"] for c in seen)


def test_llama_sidecar_is_never_a_service_target():
    """The llama sidecar is not in the discovery vocabulary at all."""
    assert "llama" not in {compose_ops.API_SERVICE, compose_ops.DB_SERVICE}


def test_api_container_wins_when_llama_sidecar_coexists(monkeypatch):
    """hindsight-app + hindsight-llama running side by side.

    The old discovery filtered `docker ps` by the substring "hindsight" and
    took the first match, which could be the llama.cpp sidecar. The compose
    lookup must return the API container and never the sidecar.
    """
    running = ["hindsight-app", "hindsight-llama"]
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if args[:2] == ["docker", "ps"]:
            # The old, broken lookup: both containers match the filter.
            return FakeCompleted(stdout="\n".join(running) + "\n")
        if "ps" in args and args[-1] == "hindsight":
            # The compose lookup: only the API service resolves.
            return FakeCompleted(stdout="api-container-id\n")
        if "inspect" in args:
            return FakeCompleted(stdout="/hindsight-app\n")
        return FakeCompleted(stdout="", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    adapter = DatabaseAdapter("basic", compose_file=Path("/tmp/hindsight.yaml"),
                              project_name="hindsight")
    resolved = adapter.api_container()
    assert resolved.handle == "api-container-id"
    assert "hindsight-llama" not in resolved.handle
    # The sidecar must never have been considered.
    assert not any(c[:2] == ["docker", "ps"] for c in calls)


def test_production_db_service_is_resolved_not_guessed(monkeypatch):
    """Production dumps go through the `db` service of the prod project."""
    seen = []

    def fake_run(args, **kwargs):
        seen.append(list(args))
        if "ps" in args and args[-1] == "db":
            return FakeCompleted(stdout="db-container-id\n")
        return FakeCompleted(stdout="", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    adapter = DatabaseAdapter("production", compose_file=Path("/tmp/prod.yaml"),
                              project_name="hindsight-prod")
    assert adapter.db_container().handle == "db-container-id"
    lookup = [c for c in seen if c[:2] == ["docker", "compose"]][0]
    assert lookup[-3:] == ["ps", "-q", "db"], lookup
    assert "hindsight-prod" in lookup, lookup


# ── P1-2: restore preflight gate ───────────────────────────────────────

def test_restore_refuses_directory_with_two_artifacts(tmp_path):
    """Two artifacts in one directory is not a backup: refuse."""
    directory = tmp_path / "backup"
    _make_backup(directory)
    (directory / "other-backup.zip").write_bytes(b"second")

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "2 artifacts" in str(excinfo.value)


def test_restore_refuses_missing_manifest(tmp_path):
    directory = tmp_path / "backup"
    _make_backup(directory, write_manifest=False)

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "manifest" in str(excinfo.value).lower()


def test_restore_refuses_corrupt_manifest(tmp_path):
    directory = tmp_path / "backup"
    _make_backup(directory)
    (directory / "manifest.json").write_text("{not json", encoding="utf-8")

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "not valid JSON" in str(excinfo.value)


def test_restore_refuses_manifest_missing_field(tmp_path):
    directory = tmp_path / "backup"
    _make_backup(directory)
    manifest = json.loads((directory / "manifest.json").read_text())
    del manifest["deployment_mode"]
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "deployment_mode" in str(excinfo.value)


def test_restore_refuses_manifest_that_is_not_a_json_object(tmp_path):
    """A manifest must be a JSON object; a list or scalar is not one."""
    directory = tmp_path / "backup"
    _make_backup(directory)
    (directory / "manifest.json").write_text('["not", "an", "object"]', encoding="utf-8")

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "not a JSON object" in str(excinfo.value)


def test_restore_refuses_artifact_name_mismatch(tmp_path):
    directory = tmp_path / "backup"
    _make_backup(directory)
    manifest = json.loads((directory / "manifest.json").read_text())
    manifest["artifact"] = "somebody-elses.zip"
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "names artifact" in str(excinfo.value)


def test_restore_refuses_size_mismatch(tmp_path):
    directory = tmp_path / "backup"
    _make_backup(directory)
    manifest = json.loads((directory / "manifest.json").read_text())
    manifest["size_bytes"] = manifest["size_bytes"] + 100
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "size" in str(excinfo.value)


def test_restore_refuses_checksum_mismatch(tmp_path):
    directory = tmp_path / "backup"
    _make_backup(directory)
    manifest = json.loads((directory / "manifest.json").read_text())
    manifest["backup_checksum"] = "sha256:" + "0" * 64
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "checksum" in str(excinfo.value)


def test_restore_refuses_deployment_mode_mismatch(tmp_path):
    """A basic backup must not be restored into a production instance."""
    directory = tmp_path / "backup"
    _make_backup(directory, mode="basic")

    manager = RestoreManager("production")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "mode" in str(excinfo.value).lower()


def test_restore_refuses_unsupported_backup_version(tmp_path):
    directory = tmp_path / "backup"
    _make_backup(directory, backup_version="99.0")

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="whatever")
    assert "backup version" in str(excinfo.value)


def test_preflight_reports_every_check(tmp_path):
    """The gate explains itself: one entry per check, ok / failed."""
    directory = tmp_path / "backup"
    _make_backup(directory, mode="basic")

    manager = RestoreManager("production")
    report = manager.preflight(directory)
    assert report["ok"] is False
    assert "deployment_mode" in report["failed"]
    for name in ("artifact_unique", "checksum", "manifest", "manifest_artifact",
                 "manifest_size", "manifest_checksum", "deployment_mode",
                 "backup_version"):
        assert name in report["checks"], name
        assert "detail" in report["checks"][name]


def test_preflight_passes_for_an_intact_backup(tmp_path):
    directory = tmp_path / "backup"
    _make_backup(directory, mode="basic")

    manager = RestoreManager("basic")
    report = manager.preflight(directory)
    assert report["ok"] is True
    assert report["failed"] == []


# ── P1-2: authorisation gate before any write ─────────────────────────

def test_restore_without_authorisation_runs_no_command(tmp_path, monkeypatch):
    """An unauthorised restore must not even reach the migration."""
    directory = tmp_path / "backup"
    _make_backup(directory)

    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return FakeCompleted(stdout="", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="hindsight-app")
    assert calls == [], f"unauthorised restore issued commands: {calls}"
    assert "not authorized" in str(excinfo.value)


def test_unauthorised_restore_reports_pending_actions(tmp_path, monkeypatch):
    """The refusal lists what WOULD have happened."""
    directory = tmp_path / "backup"
    _make_backup(directory)

    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: FakeCompleted(stdout="", returncode=0))

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="hindsight-app")
    message = str(excinfo.value)
    assert "run-db-migration" in message
    assert "hindsight-app" in message


def test_authorised_restore_runs_migration_after_preflight(tmp_path, monkeypatch):
    """With authorisation the migration runs — but only after the gate."""
    directory = tmp_path / "backup"
    _make_backup(directory)

    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return FakeCompleted(stdout="ok\n", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    manager = RestoreManager("basic")
    manager.restore(directory, container="hindsight-app", yes=True, authorized=True)
    assert any("run-db-migration" in c for c in calls)


def test_unauthorised_restore_of_invalid_backup_reports_gate_not_authorisation(
        tmp_path, monkeypatch):
    """A broken backup is refused on the gate, before authorisation."""
    directory = tmp_path / "backup"
    _make_backup(directory, backup_version="99.0")

    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: FakeCompleted(stdout="", returncode=0))

    manager = RestoreManager("basic")
    with pytest.raises(RestoreError) as excinfo:
        manager.restore(directory, container="hindsight-app")
    assert "preflight" in str(excinfo.value)


def test_drill_refuses_invalid_backup(tmp_path, monkeypatch):
    """A drill cannot prove a backup that a real restore would refuse."""
    directory = tmp_path / "backup"
    _make_backup(directory, mode="basic")

    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: FakeCompleted(stdout="", returncode=0))

    manager = RestoreManager("production")
    with pytest.raises(RestoreError):
        manager.drill(directory)


# ── P1-3: artifact uniqueness and backup ids ──────────────────────────

def test_list_backups_skips_ambiguous_directories(tmp_path):
    """A directory with two artifacts is reported, not reduced to one."""
    good = _make_backup(tmp_path / "good")
    bad = _make_backup(tmp_path / "bad")
    (bad / "second.zip").write_bytes(b"another")

    manager = BackupManager(output_dir=tmp_path, mode="basic")
    found = manager.list_backups()
    assert [b.directory for b in found] == [good]
    problems = manager.problems()
    assert len(problems) == 1
    assert problems[0]["directory"] == str(bad)
    assert "2 artifacts" in problems[0]["reason"]


def test_inspect_refuses_ambiguous_directory(tmp_path):
    bad = _make_backup(tmp_path / "bad")
    (bad / "second.zip").write_bytes(b"another")

    manager = BackupManager(output_dir=tmp_path, mode="basic")
    with pytest.raises(BackupError) as excinfo:
        manager.inspect(bad)
    assert "2 artifacts" in str(excinfo.value)


def test_inspect_refuses_manifest_naming_another_artifact(tmp_path):
    directory = _make_backup(tmp_path / "backup")
    manifest = json.loads((directory / "manifest.json").read_text())
    manifest["artifact"] = "wrong.zip"
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    manager = BackupManager(output_dir=tmp_path, mode="basic")
    with pytest.raises(BackupError):
        manager.inspect(directory)


def test_backup_id_is_a_uuid_and_never_collides(tmp_path):
    """Second-resolution timestamps could collide; UUIDs cannot."""
    ids = {BackupManager.new_backup_id() for _ in range(100)}
    assert len(ids) == 100
    labelled = BackupManager.new_backup_id("pre-upgrade-v1.3.0")
    assert labelled.startswith("pre-upgrade-v1.3.0-")
    assert len(labelled.rsplit("-", 1)[1]) == 32


def test_create_refuses_to_overwrite_an_existing_backup_directory(tmp_path,
                                                                 monkeypatch):
    """An existing backup directory must never be overwritten."""
    existing = tmp_path / "backup-id"
    existing.mkdir()
    (existing / "keep-me.txt").write_text("precious", encoding="utf-8")

    def fake_run(args, **kwargs):
        if "ps" in args:
            return FakeCompleted(stdout="container-id\n")
        if "inspect" in args:
            return FakeCompleted(stdout="/hindsight-app\n")
        return FakeCompleted(stdout="", returncode=1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(BackupManager, "new_backup_id", staticmethod(lambda label=None: "backup-id"))

    manager = BackupManager(output_dir=tmp_path, mode="basic",
                            compose_file=Path("/tmp/hindsight.yaml"))
    with pytest.raises(RuntimeError) as excinfo:
        manager.create()
    assert "refusing to overwrite" in str(excinfo.value)
    assert (existing / "keep-me.txt").read_text() == "precious"


# ── P1-3: retention protects verified backups ─────────────────────────

def test_retention_never_deletes_a_restore_verified_backup(tmp_path):
    """A proven recovery point is not garbage."""
    verified = _make_backup(tmp_path / "verified", manifest={"restore_verified": True})
    plain = _make_backup(tmp_path / "plain")
    newest = _make_backup(tmp_path / "newest")
    # Order them: verified (oldest) < plain < newest, so `keep=1` leaves two
    # candidates: the verified one (protected) and the plain one (removable).
    for directory, created in ((verified, "2020-01-01T00:00:00Z"),
                               (plain, "2021-01-01T00:00:00Z"),
                               (newest, "2022-01-01T00:00:00Z")):
        manifest = json.loads((directory / "manifest.json").read_text())
        manifest["created_at"] = created
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    manager = BackupManager(output_dir=tmp_path, mode="basic")
    result = manager.apply_retention(1)
    assert verified.is_dir(), "a restore-verified backup was deleted"
    assert str(verified) in result["protected"]
    assert not plain.is_dir(), "the unprotected stale backup should have been removed"
    assert str(plain) in result["removed"]
    assert newest.is_dir()


def test_retention_plan_matches_what_apply_retention_does(tmp_path):
    """The pre-report must not promise deletions the apply cannot perform."""
    verified = _make_backup(tmp_path / "verified", manifest={"restore_verified": True})
    plain = _make_backup(tmp_path / "plain")
    newest = _make_backup(tmp_path / "newest")
    for directory, created in ((verified, "2020-01-01T00:00:00Z"),
                               (plain, "2021-01-01T00:00:00Z"),
                               (newest, "2022-01-01T00:00:00Z")):
        manifest = json.loads((directory / "manifest.json").read_text())
        manifest["created_at"] = created
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    manager = BackupManager(output_dir=tmp_path, mode="basic")
    plan = manager.retention_plan(1)
    result = manager.apply_retention(1)
    assert {str(b.directory) for b in plan["removable"]} == set(result["removed"])
    assert {str(b.directory) for b in plan["protected"]} == set(result["protected"])


# ── CLI wiring ────────────────────────────────────────────────────────

def test_cli_backup_retention_reports_protected_backups(tmp_path):
    """The pre-report must show the protected entries, not just the count."""
    from typer.testing import CliRunner

    from hindsight_deploy.cli import app

    _make_backup(tmp_path / "verified", manifest={"restore_verified": True})
    _make_backup(tmp_path / "plain")
    newest = _make_backup(tmp_path / "newest")
    for directory, created in ((tmp_path / "verified", "2020-01-01T00:00:00Z"),
                               (tmp_path / "plain", "2021-01-01T00:00:00Z"),
                               (newest, "2022-01-01T00:00:00Z")):
        manifest = json.loads((directory / "manifest.json").read_text())
        manifest["created_at"] = created
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    result = CliRunner().invoke(app, ["backup-retention", "--keep", "1",
                                      "--output", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "受保护" in result.output
    assert "verified" in result.output
    assert "plain" in result.output
    # The report must not promise the protected backup's deletion.
    assert "将删除 1 个" in result.output


def test_cli_backup_restore_refuses_unusable_backup(tmp_path):
    """The CLI path runs the same gate as the library path."""
    from typer.testing import CliRunner

    from hindsight_deploy.cli import app

    directory = _make_backup(tmp_path / "backup", mode="basic")
    result = CliRunner().invoke(app, ["--mode", "production", "backup-restore",
                                      str(directory), "--yes"])
    assert result.exit_code == 1
    assert "恢复失败" in result.output


def test_cli_backup_list_flags_ambiguous_directories(tmp_path):
    """An ambiguous backup directory is reported, not silently listed."""
    from typer.testing import CliRunner

    from hindsight_deploy.cli import app

    good = _make_backup(tmp_path / "good")
    bad = _make_backup(tmp_path / "bad")
    (bad / "second.zip").write_bytes(b"another")

    result = CliRunner().invoke(app, ["backup-list", "--output", str(tmp_path)])
    assert result.exit_code == 0, result.output
    # The ambiguous directory is reported with its reason...
    assert "跳过" in result.output
    assert str(bad) in result.output
    assert "2 artifacts" in result.output
    # ...and it is NOT listed as a usable backup.
    listing = result.output.split("备份 (")[1]
    assert listing.count("- ") == 1, listing
    assert str(good) in listing
    assert str(bad) not in listing


# ── CLI commands carry the compose project ────────────────────────────

def test_cli_backup_restore_uses_the_production_compose_project(tmp_path,
                                                                monkeypatch):
    """`--mode production` must resolve the production stack, not basic.

    The container is found through `docker compose -p <project> ps -q
    hindsight`; using the wrong project name would target the other stack
    (or fail to find one at all).
    """
    from typer.testing import CliRunner

    from hindsight_deploy.cli import app

    directory = _make_backup(tmp_path / "backup", mode="production")
    seen = []

    def fake_run(args, **kwargs):
        seen.append(list(args))
        if "ps" in args and args[-1] == "hindsight":
            return FakeCompleted(stdout="prod-api-container\n")
        return FakeCompleted(stdout="ok\n", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = CliRunner().invoke(app, ["--mode", "production", "backup-restore",
                                      str(directory), "--yes"])
    assert result.exit_code == 0, result.output
    compose_calls = [c for c in seen if c[:2] == ["docker", "compose"]]
    assert compose_calls, "the restore did not resolve a compose container"
    lookup = compose_calls[0]
    assert "hindsight-prod" in lookup, lookup
    assert lookup[-3:] == ["ps", "-q", "hindsight"], lookup
