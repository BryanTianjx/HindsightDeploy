"""Client Integration: adapters for MCP clients that consume Hindsight.

The audit's architecture puts client-specific logic behind an adapter layer
instead of inside the deployment engine:

    Hindsight Deploy Toolkit
      +-- Deployment / Memory Bank / Backup / Monitoring
      +-- Client Integration
            +-- Hermes Adapter
            +-- Cursor Adapter
            +-- Codex Adapter
            +-- Generic MCP Adapter

Each adapter knows three things the core does not: where its configuration
lives, how to point it at a Hindsight endpoint, and how to verify that the
client really uses that endpoint (config written != client using it).
"""
from .adapters import (
    ClientAdapter,
    CodexAdapter,
    CursorAdapter,
    GenericMcpAdapter,
    HermesAdapter,
    get_adapter,
    available_targets,
)
from .validation import validate_client, ClientValidation

__all__ = [
    "ClientAdapter",
    "HermesAdapter",
    "CursorAdapter",
    "CodexAdapter",
    "GenericMcpAdapter",
    "get_adapter",
    "available_targets",
    "validate_client",
    "ClientValidation",
]
