"""Append-only audit log for toolkit operations.

The upstream server has its own audit log (``audit_log`` feature flag), but
the toolkit also performs destructive and security-relevant actions locally
(deleting banks, restoring databases, switching client configuration). Those
need a local, tamper-evident record that does not depend on the server being
reachable.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_AUDIT_LOG = Path.home() / ".hindsight" / "state" / "audit.log"


class AuditLog:
    """Append-only JSONL audit log with a per-entry hash chain.

    Each record carries the SHA-256 of the previous record, so a removed or
    edited line breaks the chain and is detectable with :meth:`verify`.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or DEFAULT_AUDIT_LOG

    def _last_hash(self) -> str:
        if not self.path.exists():
            return "0" * 64
        last = ""
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    last = line
        if not last:
            return "0" * 64
        try:
            return json.loads(last).get("entry_hash", "0" * 64)
        except json.JSONDecodeError:
            return "0" * 64

    def record(self, action: str, **fields: Any) -> Dict[str, Any]:
        """Append one action and return the stored entry."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        previous = self._last_hash()
        entry: Dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "action": action,
            "previous_hash": previous,
        }
        entry.update(fields)
        payload = json.dumps(
            {k: v for k, v in entry.items() if k != "entry_hash"},
            sort_keys=True, ensure_ascii=False, default=str,
        )
        entry["entry_hash"] = hashlib.sha256(
            (previous + payload).encode("utf-8")
        ).hexdigest()
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return entry

    def entries(self) -> List[Dict[str, Any]]:
        """All entries, oldest first."""
        if not self.path.exists():
            return []
        out: List[Dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    def verify(self) -> Dict[str, Any]:
        """Check the hash chain; report the first broken entry if any."""
        previous = "0" * 64
        entries = self.entries()
        for index, entry in enumerate(entries):
            if entry.get("previous_hash") != previous:
                return {"valid": False, "broken_at": index, "reason": "previous_hash mismatch"}
            payload = json.dumps(
                {k: v for k, v in entry.items() if k != "entry_hash"},
                sort_keys=True, ensure_ascii=False, default=str,
            )
            expected = hashlib.sha256((previous + payload).encode("utf-8")).hexdigest()
            if entry.get("entry_hash") != expected:
                return {"valid": False, "broken_at": index, "reason": "entry_hash mismatch"}
            previous = expected
        return {"valid": True, "entries": len(entries)}


__all__ = ["AuditLog", "DEFAULT_AUDIT_LOG"]
