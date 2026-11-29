"""Memory Governance Adapter.

The audit drew a three-layer boundary that the project must not blur:

    Desired State    manifest declaration        (implemented)
    Server State     what the Hindsight API stores (partly implemented)
    Governance State local execution/authorisation/review (partly implemented)

The gap: manifest fields such as ``ownership``, ``scope``, ``exclusions``
and ``recording_policy`` are *local metadata*. They are not enforced by the
server, and pretending otherwise would be a false security claim.

This adapter makes that boundary operational:

* it evaluates the local policy for a write attempt (is this bank writable by
  this caller? is this content excluded?),
* it states plainly that the decision is enforced **locally** (by the
  toolkit), not by the server, and
* it produces a report showing which policy fields are actually enforced.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class Policy:
    """Local governance policy for one bank."""

    bank_id: str
    ownership: Dict[str, str] = field(default_factory=dict)
    scope: Dict[str, Any] = field(default_factory=dict)
    exclusions: Dict[str, Any] = field(default_factory=dict)
    recording_policy: Dict[str, Any] = field(default_factory=dict)
    tags: List[str] = field(default_factory=list)

    @classmethod
    def from_manifest(cls, manifest: Dict[str, Any]) -> "Policy":
        return cls(
            bank_id=manifest.get("bank_id", ""),
            ownership=manifest.get("ownership", {}) or {},
            scope=manifest.get("scope", {}) or {},
            exclusions=manifest.get("exclusions", {}) or {},
            recording_policy=manifest.get("recording_policy", {}) or {},
            tags=list(manifest.get("tags", []) or []),
        )

    # ── write admission ──────────────────────────────────────────────────
    def admits_write(self, actor: str, content: str) -> "GovernanceDecision":
        """Decide whether a write should proceed, and say which rule decided."""
        decision = GovernanceDecision(bank_id=self.bank_id, actor=actor)

        owners = self.ownership.get("owners") or self.ownership.get("owner")
        if isinstance(owners, str):
            owners = [owners]
        if owners:
            if actor not in owners:
                decision.deny(
                    "ownership",
                    f"actor {actor!r} is not in ownership.owners {list(owners)}",
                )
                return decision

        excluded = self.exclusions.get("patterns") or self.exclusions.get("content")
        if isinstance(excluded, str):
            excluded = [excluded]
        for pattern in excluded or []:
            if fnmatch.fnmatch(content.lower(), str(pattern).lower()):
                decision.deny("exclusions", f"content matches excluded pattern {pattern!r}")
                return decision

        mode = (self.recording_policy.get("mode") or "").lower()
        if mode in {"read_only", "readonly", "frozen"}:
            decision.deny("recording_policy",
                          f"recording_policy.mode={mode!r} forbids new writes")
            return decision

        decision.allow("policy", "no local rule forbids this write")
        return decision

    def scope_summary(self) -> Dict[str, Any]:
        return {"scope": self.scope, "enforced_locally": True}


@dataclass
class GovernanceDecision:
    """Outcome of a governance evaluation."""

    bank_id: str
    actor: str = ""
    allowed: bool = True
    rule: str = ""
    reason: str = ""

    def allow(self, rule: str, reason: str) -> "GovernanceDecision":
        self.allowed, self.rule, self.reason = True, rule, reason
        return self

    def deny(self, rule: str, reason: str) -> "GovernanceDecision":
        self.allowed, self.rule, self.reason = False, rule, reason
        return self

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bank_id": self.bank_id,
            "actor": self.actor,
            "allowed": self.allowed,
            "decided_by": self.rule,
            "reason": self.reason,
            "enforcement": "local (toolkit-side); the Hindsight server does not "
                           "enforce manifest ownership/scope/exclusions/recording_policy",
        }


class GovernanceAdapter:
    """Evaluates local governance policy for banks."""

    def __init__(self, policies: Optional[List[Policy]] = None) -> None:
        self.policies: Dict[str, Policy] = {p.bank_id: p for p in (policies or [])}

    @classmethod
    def from_manifests(cls, manifests: List[Dict[str, Any]]) -> "GovernanceAdapter":
        return cls([Policy.from_manifest(m) for m in manifests])

    def policy_for(self, bank_id: str) -> Optional[Policy]:
        return self.policies.get(bank_id)

    def check_write(self, bank_id: str, actor: str, content: str) -> GovernanceDecision:
        """Evaluate a write against the local policy."""
        policy = self.policy_for(bank_id)
        if policy is None:
            return GovernanceDecision(bank_id, actor).allow(
                "no_policy", "no governance policy declared for this bank")
        return policy.admits_write(actor, content)

    def report(self) -> Dict[str, Any]:
        """Which policy fields are enforced locally vs not enforced at all."""
        return {
            "report_version": "1.0",
            "banks": [
                {
                    "bank_id": policy.bank_id,
                    "ownership": policy.ownership,
                    "scope": policy.scope,
                    "exclusions": policy.exclusions,
                    "recording_policy": policy.recording_policy,
                    "enforced_locally": ["ownership", "exclusions", "recording_policy"],
                    "declared_but_not_enforced": ["scope"],
                    "note": "the Hindsight API does not enforce these fields; "
                            "they are toolkit-side governance only",
                }
                for policy in self.policies.values()
            ],
        }


__all__ = ["GovernanceAdapter", "GovernanceDecision", "Policy"]
