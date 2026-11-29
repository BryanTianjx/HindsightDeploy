# Hindsight Deployment & Operations Toolkit
"""Hindsight External Deployment and Operations Toolkit.

Single source of truth for the package version is ``pyproject.toml``
(``[project].version``).  When installed, ``importlib.metadata`` reports it;
from a source tree without an install we fall back to reading pyproject.toml.
"""
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from pathlib import Path
import re


def _resolve_version() -> str:
    # Prefer the source tree's pyproject.toml: it is the repo's declared
    # version and stays correct even when a stale editable install metadata
    # is present. Fall back to installed distribution metadata (wheel, no
    # source tree), then to a dev placeholder.
    try:
        pyproject = Path(__file__).resolve().parents[4] / "pyproject.toml"
        match = re.search(
            r'^version\s*=\s*"([^"]+)"',
            pyproject.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if match:
            return match.group(1)
    except OSError:
        pass
    for dist in ("hindsight-deploy", "hindsight_deploy"):
        try:
            return _pkg_version(dist)
        except PackageNotFoundError:
            continue
    return "0.0.0.dev0"


__version__ = _resolve_version()
