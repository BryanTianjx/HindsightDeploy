"""Operations subsystem: backup, restore, health, evidence, audit log.

This package turns the audit's P2 requirements into reusable units:

- ``backup``     Backup Manager + artifact manager (checksum + manifest)
- ``restore``    Restore Manager + integrity verification + recovery evidence
- ``health``     Health Monitor (API, database, version/features, LLM reachability)
- ``evidence``   Deployment evidence records (machine-readable outcome)
- ``audit``      Append-only local audit log of toolkit operations
"""
