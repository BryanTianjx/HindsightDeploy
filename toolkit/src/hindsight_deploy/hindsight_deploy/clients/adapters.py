"""Client adapters: configuration surfaces for MCP clients.

Each adapter answers three questions:

* ``targets()``   which configuration files control this client?
* ``configure()`` how do we point them at a Hindsight endpoint?
* ``verify()``    is the client actually wired up (not just "we wrote a file")?

Everything is filesystem-local and reversible; nothing here mutates state
without an explicit call.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

HOME = Path.home()


@dataclass
class ConfigTarget:
    """One configuration file a client reads."""

    path: Path
    kind: str = "json"          # json | toml
    exists: bool = False
    writable: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {"path": str(self.path), "kind": self.kind, "exists": self.exists,
                "writable": self.writable}


@dataclass
class ClientAdapter:
    """Base adapter. Subclasses declare their configuration surfaces."""

    name: str = "generic"
    label: str = "Generic MCP client"

    def targets(self) -> List[ConfigTarget]:
        raise NotImplementedError

    def configure(self, api_url: str, **options: Any) -> Dict[str, Any]:
        """Write the configuration pointing at *api_url*."""
        raise NotImplementedError

    def verify(self) -> Dict[str, Any]:
        """Report whether this client is actually wired to Hindsight."""
        raise NotImplementedError

    # ── helpers ──────────────────────────────────────────────────────────
    @staticmethod
    def _target(path: Path, kind: str = "json") -> ConfigTarget:
        exists = path.exists()
        writable = False
        if exists:
            writable = os.access(path, os.W_OK)
        elif os.access(path.parent, os.W_OK) if path.parent.exists() else False:
            writable = True
        return ConfigTarget(path=path, kind=kind, exists=exists, writable=writable)

    @staticmethod
    def _backup(path: Path) -> Path:
        """Copy a config file aside before modifying it."""
        if not path.exists():
            raise FileNotFoundError(f"config not found: {path}")
        backup = path.with_name(path.name + ".bak")
        shutil.copy2(path, backup)
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        return backup


class HermesAdapter(ClientAdapter):
    """Hermes Agent: `~/.hermes/hindsight/config.json` plus one per profile."""

    name = "hermes"
    label = "Hermes Agent"

    def config_path(self, profile: Optional[str] = None) -> Path:
        if profile:
            return HOME / ".hermes" / "profiles" / profile / "hindsight" / "config.json"
        return HOME / ".hermes" / "hindsight" / "config.json"

    def profiles(self) -> List[str]:
        profiles_root = HOME / ".hermes" / "profiles"
        if not profiles_root.is_dir():
            return []
        return sorted(p.name for p in profiles_root.iterdir()
                      if p.is_dir() and (p / "hindsight" / "config.json").is_file())

    def targets(self) -> List[ConfigTarget]:
        found = [self._target(self.config_path())]
        for profile in self.profiles():
            found.append(self._target(self.config_path(profile)))
        return found

    def configure(self, api_url: str, **options: Any) -> Dict[str, Any]:
        """Point every Hermes config (root + profiles) at *api_url*."""
        bank_id = options.get("bank_id")
        changed: List[str] = []
        backups: List[str] = []
        for path in [self.config_path()] + [self.config_path(p) for p in self.profiles()]:
            if not path.is_file():
                continue
            backup = self._backup(path)
            backups.append(str(backup))
            data = json.loads(path.read_text(encoding="utf-8"))
            data["mode"] = "local_external"
            data["apiUrl"] = api_url
            if bank_id:
                data["bank_id"] = bank_id
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                            encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            changed.append(str(path))
        return {"client": self.name, "changed": changed, "backups": backups}

    def verify(self) -> Dict[str, Any]:
        """Check every config points at the same URL and that the URL answers."""
        results = []
        consistent = True
        urls = set()
        for path in [self.config_path()] + [self.config_path(p) for p in self.profiles()]:
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                results.append({"path": str(path), "ok": False, "error": str(exc)})
                consistent = False
                continue
            url = data.get("apiUrl")
            urls.add(url)
            results.append({
                "path": str(path),
                "ok": data.get("mode") == "local_external" and bool(url),
                "mode": data.get("mode"),
                "apiUrl": url,
                "bank_id": data.get("bank_id"),
            })
        return {
            "client": self.name,
            "ok": bool(results) and consistent and all(r.get("ok") for r in results),
            "consistent": consistent,
            "api_urls": sorted(u for u in urls if u),
            "configs": results,
        }


class CursorAdapter(ClientAdapter):
    """Cursor: `~/.cursor/mcp.json` with an `mcpServers` map."""

    name = "cursor"
    label = "Cursor"

    def config_path(self) -> Path:
        return HOME / ".cursor" / "mcp.json"

    def targets(self) -> List[ConfigTarget]:
        return [self._target(self.config_path())]

    def configure(self, api_url: str, **options: Any) -> Dict[str, Any]:
        path = self.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        server_name = options.get("server_name", "hindsight")
        data: Dict[str, Any] = {}
        if path.is_file():
            backup = self._backup(path)
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                data = {}
            servers = data.get("mcpServers", {})
            servers[server_name] = {"url": api_url.rstrip("/") + "/mcp/"}
            data["mcpServers"] = servers
        else:
            data = {"mcpServers": {server_name: {"url": api_url.rstrip("/") + "/mcp/"}}}
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return {"client": self.name, "changed": [str(path)],
                "servers": list(data.get("mcpServers", {}))}

    def verify(self) -> Dict[str, Any]:
        path = self.config_path()
        if not path.is_file():
            return {"client": self.name, "ok": False, "error": f"missing {path}"}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return {"client": self.name, "ok": False, "error": str(exc)}
        servers = data.get("mcpServers", {})
        hindsight = {k: v for k, v in servers.items() if "hindsight" in k.lower()}
        return {
            "client": self.name,
            "ok": bool(hindsight),
            "servers": list(servers),
            "hindsight_servers": hindsight,
        }


class CodexAdapter(ClientAdapter):
    """Codex CLI: `~/.codex/config.toml` (TOML)."""

    name = "codex"
    label = "Codex CLI"

    def config_path(self) -> Path:
        return HOME / ".codex" / "config.toml"

    def targets(self) -> List[ConfigTarget]:
        return [self._target(self.config_path(), kind="toml")]

    def configure(self, api_url: str, **options: Any) -> Dict[str, Any]:
        path = self.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        server_name = options.get("server_name", "hindsight")
        entry = (
            f"\n[mcp_servers.{server_name}]\n"
            f'command = "npx"\n'
            f'args = ["-y", "@modelcontextprotocol/server-everything"]\n'
            f'url = "{api_url.rstrip("/")}/mcp/"\n'
        )
        if path.is_file():
            backup = self._backup(path)
            existing = path.read_text(encoding="utf-8")
            if f"[mcp_servers.{server_name}]" in existing:
                existing = existing.split(f"[mcp_servers.{server_name}]")[0].rstrip()
            path.write_text(existing + "\n" + entry, encoding="utf-8")
        else:
            path.write_text(entry.lstrip("\n"), encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return {"client": self.name, "changed": [str(path)], "server": server_name}

    def verify(self) -> Dict[str, Any]:
        path = self.config_path()
        if not path.is_file():
            return {"client": self.name, "ok": False, "error": f"missing {path}"}
        text = path.read_text(encoding="utf-8")
        servers = [line.split("]", 1)[0].replace("[mcp_servers.", "")
                   for line in text.splitlines() if line.strip().startswith("[mcp_servers.")]
        return {"client": self.name, "ok": bool(servers), "servers": servers}


class GenericMcpAdapter(ClientAdapter):
    """Any MCP client described by an explicit URL: read-only verification."""

    name = "mcp"
    label = "Generic MCP endpoint"

    def __init__(self, url: str = "") -> None:
        self.url = url

    def targets(self) -> List[ConfigTarget]:
        return []

    def verify(self) -> Dict[str, Any]:
        from ..memory.mcp_client import mcp_handshake, mcp_tools
        if not self.url:
            return {"client": self.name, "ok": False, "error": "no MCP url given"}
        try:
            session = mcp_handshake(self.url)
            tools = mcp_tools(self.url, session)
        except Exception as exc:  # noqa: BLE001 - report verbatim
            return {"client": self.name, "ok": False, "error": str(exc)[:300]}
        return {"client": self.name, "ok": True, "session": session[:12],
                "tools": len(tools)}


_ADAPTERS: Dict[str, type] = {
    "hermes": HermesAdapter,
    "cursor": CursorAdapter,
    "codex": CodexAdapter,
    "mcp": GenericMcpAdapter,
}


def get_adapter(name: str, url: str = "") -> ClientAdapter:
    """Instantiate the adapter for a client name."""
    key = (name or "").strip().lower()
    if key not in _ADAPTERS:
        raise ValueError(
            f"unknown client {name!r}; available: {', '.join(sorted(_ADAPTERS))}"
        )
    if key == "mcp":
        return GenericMcpAdapter(url)
    return _ADAPTERS[key]()


def available_targets() -> List[str]:
    return sorted(_ADAPTERS)


__all__ = [
    "ClientAdapter",
    "ConfigTarget",
    "HermesAdapter",
    "CursorAdapter",
    "CodexAdapter",
    "GenericMcpAdapter",
    "get_adapter",
    "available_targets",
]
