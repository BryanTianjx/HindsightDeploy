"""Security, backup/restore, client and governance tests.

These cover the audit's P2/P3 acceptance criteria:

* Security  — TLS enforcement, permission handling, backup integrity
* Backup    — artifact management, checksum sidecars, retention (never delete all)
* Restore   — verification refuses a tampered artifact
* Clients   — adapter target discovery and configuration
* Governance— local policy decisions and the honesty of the enforcement claim
"""
import json
import os
import stat
from pathlib import Path

import pytest

from hindsight_deploy.memory.api_client import (
    ApiKeyAuth,
    AuthAdapter,
    BearerTokenAuth,
    HindsightAPIError,
    HindsightClient,
    InsecureTransportError,
    validate_base_url,
)
from hindsight_deploy.memory.governance import GovernanceAdapter, Policy
from hindsight_deploy.ops.audit import AuditLog
from hindsight_deploy.ops.backup import BackupManager
from hindsight_deploy.ops.restore import RestoreManager, RestoreError


# ── Security: TLS enforcement (SEC-05) ─────────────────────────────────

def test_loopback_http_is_allowed():
    validate_base_url("http://127.0.0.1:8888")
    validate_base_url("http://localhost:8888")


def test_remote_http_is_rejected():
    with pytest.raises(InsecureTransportError):
        validate_base_url("http://hindsight.example.com")


def test_remote_https_is_allowed():
    validate_base_url("https://hindsight.example.com")


def test_remote_http_can_be_opted_into():
    validate_base_url("http://hindsight.example.com", allow_insecure=True)


def test_unsupported_scheme_is_rejected():
    with pytest.raises(HindsightAPIError):
        validate_base_url("ftp://hindsight.example.com")


def test_client_rejects_remote_http_at_construction():
    with pytest.raises(InsecureTransportError):
        HindsightClient(base_url="http://hindsight.example.com")


# ── Security: auth adapters (SEC-06) ──────────────────────────────────

def test_default_auth_sends_no_credentials():
    assert AuthAdapter().headers() == {}


def test_bearer_and_api_key_adapters():
    assert BearerTokenAuth("t").headers() == {"Authorization": "Bearer t"}
    assert ApiKeyAuth("k").headers() == {"X-API-Key": "k"}
    assert ApiKeyAuth("k", "X-Token").headers() == {"X-Token": "k"}


# ── Backup: artifact management ────────────────────────────────────────

def _make_backup_dir(tmp_path: Path) -> Path:
    """Create a backup directory through the manager so permissions match
    the production path (0700), not the process umask."""
    directory = BackupManager.ensure_directory(tmp_path / "20260101T000000Z")
    artifact = directory / "hindsight-backup.zip"
    artifact.write_bytes(b"not-really-a-zip")
    return directory


def test_backup_writes_checksum_sidecar_and_manifest(tmp_path):
    manager = BackupManager(output_dir=tmp_path, mode="basic")
    directory = _make_backup_dir(tmp_path)
    checksum = manager.write_checksum(directory / "hindsight-backup.zip")
    manifest = manager.write_manifest(directory, directory / "hindsight-backup.zip",
                                      checksum, "test", "hindsight-app")
    assert (directory / "hindsight-backup.zip.sha256").is_file()
    assert manifest["backup_checksum"] == f"sha256:{checksum}"
    assert manifest["restore_verified"] is False
    assert manifest["deployment_mode"] == "basic"


def test_backup_artifacts_are_private(tmp_path):
    manager = BackupManager(output_dir=tmp_path, mode="basic")
    directory = _make_backup_dir(tmp_path)
    artifact = directory / "hindsight-backup.zip"
    manager.write_checksum(artifact)
    manager.write_manifest(directory, artifact, "x" * 64, "test", "c")
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(artifact).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(directory / "manifest.json").st_mode) == 0o600


def test_backup_list_and_inspect(tmp_path):
    manager = BackupManager(output_dir=tmp_path, mode="basic")
    directory = _make_backup_dir(tmp_path)
    manager.write_checksum(directory / "hindsight-backup.zip")
    found = manager.list_backups()
    assert len(found) == 1
    assert found[0].directory == directory
    info = manager.inspect(directory)
    assert info["size_bytes"] > 0
    assert info["checksum_recorded"]


def test_retention_never_deletes_every_backup(tmp_path):
    manager = BackupManager(output_dir=tmp_path, mode="basic")
    for index in range(3):
        directory = tmp_path / f"2026010{index}T000000Z"
        directory.mkdir()
        (directory / "hindsight-backup.zip").write_bytes(b"x")
    with pytest.raises(ValueError):
        manager.apply_retention(0)
    result = manager.apply_retention(1)
    assert result["kept"] == 1
    assert len(result["removed"]) == 2
    assert len(manager.list_backups()) == 1


def test_export_copies_artifact_and_sidecars(tmp_path):
    manager = BackupManager(output_dir=tmp_path, mode="basic")
    directory = _make_backup_dir(tmp_path)
    manager.write_checksum(directory / "hindsight-backup.zip")
    destination = tmp_path / "export"
    manager.export(destination, directory)
    assert (destination / "hindsight-backup.zip").is_file()
    assert (destination / "hindsight-backup.zip.sha256").is_file()
    assert stat.S_IMODE(os.stat(destination).st_mode) == 0o700


# ── Restore: integrity verification ───────────────────────────────────

def test_verify_accepts_intact_backup(tmp_path):
    manager = BackupManager(output_dir=tmp_path, mode="basic")
    directory = _make_backup_dir(tmp_path)
    manager.write_checksum(directory / "hindsight-backup.zip")
    result = RestoreManager("basic").verify(directory)
    assert result["checksum_ok"] is True


def test_verify_detects_tampered_backup(tmp_path):
    manager = BackupManager(output_dir=tmp_path, mode="basic")
    directory = _make_backup_dir(tmp_path)
    manager.write_checksum(directory / "hindsight-backup.zip")
    (directory / "hindsight-backup.zip").write_bytes(b"tampered")
    result = RestoreManager("basic").verify(directory)
    assert result["checksum_ok"] is False


def test_restore_refuses_tampered_backup(tmp_path):
    manager = BackupManager(output_dir=tmp_path, mode="basic")
    directory = _make_backup_dir(tmp_path)
    manager.write_checksum(directory / "hindsight-backup.zip")
    (directory / "hindsight-backup.zip").write_bytes(b"tampered")
    with pytest.raises(RestoreError):
        RestoreManager("basic").restore(directory, container="nonexistent")


# ── Audit log ──────────────────────────────────────────────────────────

def test_audit_log_chain_verifies(tmp_path):
    log = AuditLog(tmp_path / "audit.log")
    log.record("backup.created", artifact="/tmp/x.zip")
    log.record("restore.drill", verified=True)
    result = log.verify()
    assert result["valid"] is True
    assert result["entries"] == 2


def test_audit_log_detects_tampering(tmp_path):
    path = tmp_path / "audit.log"
    log = AuditLog(path)
    log.record("backup.created")
    log.record("restore.drill")
    lines = path.read_text().splitlines()
    entry = json.loads(lines[0])
    entry["action"] = "tampered"
    lines[0] = json.dumps(entry)
    path.write_text("\n".join(lines) + "\n")
    assert AuditLog(path).verify()["valid"] is False


# ── Governance ────────────────────────────────────────────────────────

def test_governance_denies_unauthorised_actor():
    policy = Policy(bank_id="b", ownership={"owners": ["alice"]})
    decision = policy.admits_write("bob", "hello")
    assert decision.allowed is False
    assert decision.rule == "ownership"


def test_governance_allows_owning_actor():
    policy = Policy(bank_id="b", ownership={"owners": ["alice"]})
    assert policy.admits_write("alice", "hello").allowed is True


def test_governance_denies_excluded_content():
    policy = Policy(bank_id="b", exclusions={"patterns": ["*secret*"]})
    decision = policy.admits_write("alice", "my SECRET token")
    assert decision.allowed is False
    assert decision.rule == "exclusions"


def test_governance_denies_read_only_recording_policy():
    policy = Policy(bank_id="b", recording_policy={"mode": "read_only"})
    decision = policy.admits_write("alice", "hello")
    assert decision.allowed is False
    assert decision.rule == "recording_policy"


def test_governance_decision_declares_local_enforcement():
    policy = Policy(bank_id="b")
    decision = policy.admits_write("alice", "hello")
    assert "local" in decision.to_dict()["enforcement"]
    assert "server does not" in decision.to_dict()["enforcement"]


def test_governance_report_lists_enforced_and_unenforced():
    adapter = GovernanceAdapter.from_manifests([
        {"bank_id": "b", "ownership": {"owners": ["alice"]}, "scope": {"x": 1}},
    ])
    report = adapter.report()
    row = report["banks"][0]
    assert "ownership" in row["enforced_locally"]
    assert "scope" in row["declared_but_not_enforced"]
