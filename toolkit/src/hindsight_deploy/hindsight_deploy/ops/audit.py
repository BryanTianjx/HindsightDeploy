"""Append-only audit log for toolkit operations.

The upstream server has its own audit log (``audit_log`` feature flag), but
the toolkit also performs destructive and security-relevant actions locally
(deleting banks, restoring databases, switching client configuration). Those
need a local, tamper-evident record that does not depend on the server being
reachable.

Audit finding P2-9 ("Evidence 与 Audit 的完整性") checked three things
against this module:

* *Can the hash chain detect tampering?* — Yes. Every entry carries the
  SHA-256 of the previous entry, and the entry hash covers the previous
  hash plus the entry's own payload. Editing a field, reordering lines or
  splicing a record all break the chain and are reported by :meth:`verify`.
* *Does an entry record who / when / what / with which result?* — A record
  carries the operator, the timestamp, the action, an arbitrary input
  snapshot (``inputs``) and the verification result (``outcome`` /
  ``verified``).
* *Is deleting the log itself audited?* — Previously not: a plain forward
  chain verifies as "valid" after the **tail** has been removed, because the
  surviving prefix is a perfectly valid chain, and the **head** could be
  replaced wholesale by re-computing every hash.

:class:`AuditLog` therefore anchors the chain in a sibling ``*.anchor``
file that records the hash of the first entry, the hash of the last entry
and the entry count. The anchor is the trust root outside the log itself,
so:

* replacing or truncating the **head** is detected (the head hash no
  longer matches),
* truncating the **tail** is detected (fewer entries than the anchor
  recorded),
* re-computing the whole chain after an edit is detected (the head hash
  still does not match).

The log file is 0600 and its directory 0700.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_AUDIT_LOG = Path.home() / ".hindsight" / "state" / "audit.log"

GENESIS_HASH = "0" * 64
AUDIT_VERSION = "1.1"
ANCHOR_VERSION = "1.0"


class AuditLog:
    """Append-only JSONL audit log with a per-entry hash chain.

    Each record carries the SHA-256 of the previous record, so a removed or
    edited line breaks the chain and is detectable with :meth:`verify`.
    The chain is anchored outside the log so that removing entries — from
    either end — is detectable too.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else DEFAULT_AUDIT_LOG

    # ── paths ────────────────────────────────────────────────────────────
    @property
    def anchor_path(self) -> Path:
        """File holding the chain's trust root (head/tail hashes, count)."""
        return self.path.with_name(self.path.name + ".anchor")

    @property
    def directory(self) -> Path:
        return self.path.parent

    # ── permissions ──────────────────────────────────────────────────────
    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    def _ensure_private_dir(self) -> None:
        """The state directory holds the log and its anchor: keep it private."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        self._chmod(self.directory, 0o700)

    # ── hashing ──────────────────────────────────────────────────────────
    @staticmethod
    def _payload(entry: Dict[str, Any]) -> str:
        return json.dumps(
            {k: v for k, v in entry.items() if k != "entry_hash"},
            sort_keys=True, ensure_ascii=False, default=str,
        )

    @classmethod
    def _entry_hash(cls, previous: str, entry: Dict[str, Any]) -> str:
        return hashlib.sha256(
            (previous + cls._payload(entry)).encode("utf-8")
        ).hexdigest()

    def _last_hash(self) -> str:
        if not self.path.exists():
            return GENESIS_HASH
        last = ""
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    last = line
        if not last:
            return GENESIS_HASH
        try:
            return json.loads(last).get("entry_hash", GENESIS_HASH)
        except json.JSONDecodeError:
            return GENESIS_HASH

    # ── anchor ───────────────────────────────────────────────────────────
    def _read_anchor(self) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(self.anchor_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _write_anchor(self, anchor: Dict[str, Any]) -> None:
        """Persist the anchor atomically (temp file + replace).

        A half-written anchor would either lose the trust root or make
        every subsequent verification fail with a confusing error.
        """
        tmp = self.anchor_path.with_name(self.anchor_path.name + f".{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(anchor, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, self.anchor_path)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return
        self._chmod(self.anchor_path, 0o600)

    def _update_anchor(self, first_hash: str, last_hash: str, count: int) -> None:
        anchor = {
            "anchor_version": ANCHOR_VERSION,
            "audit_version": AUDIT_VERSION,
            "head_hash": first_hash,
            "tail_hash": last_hash,
            "entries": count,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        self._write_anchor(anchor)

    # ── recording ────────────────────────────────────────────────────────
    def record(self, action: str, actor: str = "", inputs: Optional[Dict[str, Any]] = None,
               outcome: str = "", verified: Optional[bool] = None,
               **fields: Any) -> Dict[str, Any]:
        """Append one action and return the stored entry.

        The signature keeps backwards compatibility with the original
        ``record(action, **fields)`` call style: any keyword argument is
        still stored as a field. The named parameters add the three things
        the audit asked for explicitly — *who* performed the action
        (``actor``), the *input snapshot* (``inputs``) and the *verification
        result* (``outcome`` / ``verified``).
        """
        self._ensure_private_dir()
        previous = self._last_hash()
        entry: Dict[str, Any] = {
            "audit_version": AUDIT_VERSION,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "action": action,
            "previous_hash": previous,
        }
        if actor:
            entry["actor"] = actor
        if inputs:
            entry["inputs"] = inputs
        if outcome:
            entry["outcome"] = outcome
        if verified is not None:
            entry["verified"] = verified
        entry.update(fields)
        entry["entry_hash"] = self._entry_hash(previous, entry)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self._chmod(self.path, 0o600)

        # Refresh the anchor. The head hash is written once and never
        # replaced; the tail hash and the count track the log's tail.
        # The count comes from the log itself, not from the previous anchor:
        # a crash between the append and the anchor update would otherwise
        # leave the count permanently one behind.
        anchor = self._read_anchor()
        count = len(self.entries())
        if anchor is None:
            self._update_anchor(entry["entry_hash"], entry["entry_hash"], count)
        else:
            self._update_anchor(str(anchor.get("head_hash") or entry["entry_hash"]),
                                entry["entry_hash"], count)
        return entry

    # ── reading ──────────────────────────────────────────────────────────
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
        """Check the hash chain and the anchor; report the first problem.

        Detects:

        * an edited field in an entry (``entry_hash mismatch``),
        * a reordered / removed / spliced entry (``previous_hash mismatch``),
        * a replaced or truncated **head** (``anchor head mismatch``),
        * a truncated **tail** (``anchor tail mismatch`` / fewer entries).
        """
        previous = GENESIS_HASH
        entries = self.entries()
        anchor = self._read_anchor()
        for index, entry in enumerate(entries):
            if entry.get("previous_hash") != previous:
                return {"valid": False, "broken_at": index,
                        "reason": "previous_hash mismatch", "entries": len(entries)}
            expected = self._entry_hash(previous, entry)
            if entry.get("entry_hash") != expected:
                return {"valid": False, "broken_at": index,
                        "reason": "entry_hash mismatch", "entries": len(entries)}
            previous = expected

        if anchor is not None:
            anchored_count = int(anchor.get("entries", 0) or 0)
            head_hash = str(anchor.get("head_hash") or "")
            tail_hash = str(anchor.get("tail_hash") or "")
            if not entries:
                if anchored_count:
                    return {"valid": False, "broken_at": 0,
                            "reason": "log is empty but the anchor recorded "
                                      f"{anchored_count} entries (log was truncated)",
                            "entries": 0}
            else:
                if head_hash and entries[0].get("entry_hash") != head_hash:
                    return {"valid": False, "broken_at": 0,
                            "reason": "anchor head mismatch (log head was replaced "
                                      "or truncated)", "entries": len(entries)}
                if len(entries) < anchored_count:
                    return {"valid": False, "broken_at": len(entries),
                            "reason": f"anchor records {anchored_count} entries but the "
                                      f"log has {len(entries)} (entries were removed)",
                            "entries": len(entries)}
                if len(entries) > anchored_count:
                    # More entries than the anchor recorded: the anchor lagged
                    # behind (a crash between append and anchor update). The
                    # chain itself still verifies, so this is a warning, not
                    # a tampering verdict.
                    return {"valid": True, "entries": len(entries),
                            "warning": "anchor is stale (log has more entries than the "
                                       "anchor recorded); chain integrity is intact"}
                if tail_hash and entries[-1].get("entry_hash") != tail_hash:
                    return {"valid": False, "broken_at": len(entries) - 1,
                            "reason": "anchor tail mismatch (the last entry was replaced)",
                            "entries": len(entries)}
        elif entries:
            # The log exists but the anchor is gone. The chain itself is
            # still intact, but head tampering can no longer be detected:
            # the trust root is missing. Report it as valid-with-warning
            # rather than a hard failure — the chain really does verify —
            # but never let it pass silently.
            return {"valid": True, "entries": len(entries),
                    "warning": "anchor file is missing: the hash chain verifies, but "
                               "head replacement and tail truncation can no longer "
                               "be detected"}
        return {"valid": True, "entries": len(entries)}

    def summary(self) -> Dict[str, Any]:
        """A short, printable description of the log's state."""
        result = self.verify()
        entries = self.entries()
        return {
            "path": str(self.path),
            "anchor_path": str(self.anchor_path),
            "entries": len(entries),
            "valid": bool(result.get("valid")),
            "reason": result.get("reason", ""),
            "warning": result.get("warning", ""),
            "first_action": entries[0].get("action", "") if entries else "",
            "last_action": entries[-1].get("action", "") if entries else "",
            "last_timestamp": entries[-1].get("timestamp", "") if entries else "",
            "actors": sorted({str(e.get("actor")) for e in entries if e.get("actor")}),
        }


__all__ = ["AuditLog", "DEFAULT_AUDIT_LOG", "AUDIT_VERSION", "ANCHOR_VERSION", "GENESIS_HASH"]
