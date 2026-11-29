"""Deployment evidence: machine-readable proof of what an operation did.

The audit's principle "Evidence Based — 操作结果必须有可验证证据" is
implemented here: every deployment, backup, restore and drift check can
write a JSON evidence record with the inputs, the outcome and the
verification results.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

EVIDENCE_VERSION = "1.0"
DEFAULT_EVIDENCE_DIR = Path.home() / ".hindsight" / "state" / "evidence"


def timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Evidence:
    """Builds and persists evidence records."""

    def __init__(self, directory: Optional[Path] = None) -> None:
        self.directory = Path(directory) if directory else DEFAULT_EVIDENCE_DIR

    def build(self, operation: str, outcome: str = "unknown", **fields: Any) -> Dict[str, Any]:
        """Create an evidence record (not yet written)."""
        record: Dict[str, Any] = {
            "evidence_version": EVIDENCE_VERSION,
            "operation": operation,
            "outcome": outcome,
            "generated_at": timestamp(),
        }
        record.update(fields)
        return record

    def write(self, record: Dict[str, Any], path: Optional[Path] = None) -> Path:
        """Persist an evidence record and return its path."""
        if path is None:
            name = f"{record.get('operation', 'evidence')}-{timestamp().replace(':', '')}.json"
            path = self.directory / name
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, ensure_ascii=False, default=str) + "\n",
                        encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return path


__all__ = ["Evidence", "EVIDENCE_VERSION", "DEFAULT_EVIDENCE_DIR"]
