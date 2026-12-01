"""Deployment evidence: machine-readable proof of what an operation did.

The audit's principle "Evidence Based — 操作结果必须有可验证证据" is
implemented here: every deployment, backup, restore and drift check can
write a JSON evidence record with the inputs, the outcome and the
verification results.

Audit finding P2-9 ("Phase 0 需要统一 Evidence Schema") checked the
record against the audit's own list of what a piece of evidence must
contain — *操作人 / 时间 / 输入快照 / 验证结果*. Findings:

* The record carried the operation, the outcome and the generation time,
  but the **operator** and the **input snapshot** were not first-class
  fields: they only appeared if a caller happened to pass them as
  free-form keyword arguments, so consumers could not rely on them.
* The evidence **file** was 0600, but the **directory** that holds the
  evidence was created with the process umask (0755 under the default
  umask 0002). The filenames leak operation names and timings to any local
  user, and a directory listing plus a partially readable file is enough
  to learn what a deployment did.
* Nothing recorded that the evidence had been written or verified.

:class:`Evidence` therefore:

* has a documented schema with ``actor``, ``inputs`` and ``verification``
  as named fields (still accepting arbitrary extra fields),
* writes into a 0700 directory and keeps every evidence file at 0600,
* stamps each record with the content hash of its own canonical form, so a
  record can be checked for tampering after the fact, and
* provides :meth:`verify` to re-check a written record against that hash.

The schema is versioned (``EVIDENCE_VERSION``) so that consumers can
detect records written by an older toolkit.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

EVIDENCE_VERSION = "1.1"
DEFAULT_EVIDENCE_DIR = Path.home() / ".hindsight" / "state" / "evidence"

# The fields every evidence record carries. Consumers may rely on these
# names being present (or explicitly empty), instead of guessing whether a
# caller happened to pass them.
REQUIRED_FIELDS = (
    "evidence_version",
    "operation",
    "outcome",
    "actor",
    "generated_at",
    "inputs",
    "verification",
)


def timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _canonical(record: Dict[str, Any]) -> str:
    """Canonical form of a record (used for the content hash)."""
    payload = {k: v for k, v in record.items() if k != "record_hash"}
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)


def record_hash(record: Dict[str, Any]) -> str:
    """SHA-256 of a record's canonical form."""
    return hashlib.sha256(_canonical(record).encode("utf-8")).hexdigest()


class Evidence:
    """Builds and persists evidence records."""

    def __init__(self, directory: Optional[Path] = None) -> None:
        self.directory = Path(directory) if directory else DEFAULT_EVIDENCE_DIR

    # ── building ─────────────────────────────────────────────────────────
    def build(self, operation: str, outcome: str = "unknown",
              actor: str = "", inputs: Optional[Dict[str, Any]] = None,
              verification: Optional[Dict[str, Any]] = None,
              **fields: Any) -> Dict[str, Any]:
        """Create an evidence record (not yet written).

        The named arguments are the audit's required fields:

        * ``actor`` — who performed the operation,
        * ``inputs`` — the input snapshot the operation ran against,
        * ``verification`` — how the result was verified.

        Any further keyword argument is stored as an extra field, so
        existing callers keep working unchanged.
        """
        record: Dict[str, Any] = {
            "evidence_version": EVIDENCE_VERSION,
            "operation": operation,
            "outcome": outcome,
            "actor": actor,
            "generated_at": timestamp(),
            "inputs": dict(inputs) if inputs else {},
            "verification": dict(verification) if verification else {},
        }
        record.update(fields)
        record["record_hash"] = record_hash(record)
        return record

    # ── writing ──────────────────────────────────────────────────────────
    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    def ensure_directory(self) -> Path:
        """Create the evidence directory with 0700.

        The directory is tightened even when it already exists: a directory
        created earlier with a wider mode must not keep exposing the
        operation names in its file names.
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        self._chmod(self.directory, 0o700)
        return self.directory

    def write(self, record: Dict[str, Any], path: Optional[Path] = None) -> Path:
        """Persist an evidence record and return its path.

        The record's content hash is (re)computed at write time, so a
        record that was edited in memory before being written still gets a
        hash that matches what actually landed on disk.
        """
        self.ensure_directory()
        if path is None:
            name = f"{record.get('operation', 'evidence')}-{timestamp().replace(':', '')}.json"
            path = self.directory / name
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._chmod(path.parent, 0o700)
        stored = dict(record)
        stored.pop("record_hash", None)
        stored["record_hash"] = record_hash(stored)
        path.write_text(json.dumps(stored, indent=2, ensure_ascii=False, default=str) + "\n",
                        encoding="utf-8")
        self._chmod(path, 0o600)
        return path

    # ── verification ─────────────────────────────────────────────────────
    def verify(self, path: Path) -> Dict[str, Any]:
        """Re-check a written evidence record against its content hash."""
        path = Path(path)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"valid": False, "path": str(path),
                    "reason": f"evidence record unreadable: {exc}"}
        if not isinstance(record, dict):
            return {"valid": False, "path": str(path),
                    "reason": "evidence record is not a JSON object"}
        stored = record.get("record_hash")
        expected = record_hash(record)
        missing = [f for f in REQUIRED_FIELDS if f not in record]
        return {
            "valid": stored == expected,
            "path": str(path),
            "recorded_hash": stored,
            "expected_hash": expected,
            "missing_fields": missing,
            "reason": "" if stored == expected else "record_hash mismatch (record was modified)",
        }


__all__ = [
    "Evidence",
    "EVIDENCE_VERSION",
    "DEFAULT_EVIDENCE_DIR",
    "REQUIRED_FIELDS",
    "record_hash",
    "timestamp",
]
