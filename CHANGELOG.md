# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] - 2026-11-29

### Added

- **Backup Manager** (`hindsight-deploy backup`): runtime container/`pg_dump`
  resolution instead of hard-coded names; upstream `hindsight-admin backup`
  preferred, `pg_dump` fallback; SHA-256 sidecar and `manifest.json`; explicit
  `0700`/`0600` permissions.
- **Restore Manager**: `backup-restore`, `backup-verify`, `backup-drill`
  (recovery drill in a throwaway container that proves the artifact restores),
  `backup-list`, `backup-inspect`, `backup-retention`, `backup-export`.
- **Health Monitor**: per-check verdicts for docker, containers (incl.
  `unhealthy` detection), API, database, version, and an optional live LLM
  inference probe.
- **Deployment evidence**: machine-readable JSON records for health, upgrade
  and deploy operations.
- **Audit log** (`hindsight-deploy audit`): append-only JSONL with a SHA-256
  hash chain (`--verify` detects tampering).
- **Client Integration layer**: `clients/` package with Hermes, Cursor, Codex
  and generic MCP adapters; `client-targets` / `client-configure` commands;
  full validation chain (config → API → MCP handshake → tool discovery →
  bank access → recall → retain).
- **Memory Governance Adapter**: local policy evaluation for
  ownership/exclusions/recording_policy, with an explicit statement that these
  are toolkit-side rules, not server-enforced ones.
- **Metrics Adapter**: `hindsight-deploy metrics` summarises the upstream
  Prometheus endpoint.
- **Upgrade command** (`hindsight-deploy upgrade --tag`): backup gate, tag
  diff, `.env` rewrite with backup, evidence record.
- **Web UI entry point** (`hindsight-deploy web`): points at the upstream
  Hindsight Control Plane. This project deliberately does **not** build its
  own web UI.
- **Deploy pipeline**: `deploy.sh` now runs Preflight → config validation →
  cosign verification → digest resolution → backup gate → deploy → migration
  check → health check → LLM inference check → evidence report.
- **Digest pinning**: compose files accept `HINDSIGHT_IMAGE` (a
  `repo@sha256:...` reference), so a deployment is reproducible and a mutable
  tag cannot shift underneath it.
- **Resource limits**: CPU/memory limits and reservations for the Hindsight
  and PostgreSQL services.
- **Control Plane access key**: `HINDSIGHT_CP_ACCESS_KEY` for the web UI.
- **Provisioning state versioning**: v1 → v2 migration that preserves seed
  history instead of dropping it.
- `toolkit/scripts/hindsight_backup_cron.sh` and
  `toolkit/scripts/hindsight_restore.sh` — the backup script referenced by
  the systemd catch-up unit now actually exists.

### Fixed

- Production compose defaulted its LLM endpoint to the profile-gated llama
  sidecar, so a default deployment had no working inference path.
- `hindsight-deploy validate` printed a fixed success marker for the Bank
  isolation check regardless of the result.
- `hindsight-deploy banks-permissions write` reported a write grant based
  only on the bank existing.
- `save_env_file` parsed `"0600"` as decimal `6` instead of octal `0o600`,
  and truncated the file before writing it.
- `ssh_cmd` passed `-c` (a cipher option) where the remote command belonged.
- `docker_compose_cmd` fell back to `.env.example`, which never satisfied
  Compose's literal `env_file: [".env"]`; it now fails closed with an
  actionable message.
- `hindsight-deploy health` counted running containers without checking
  whether they were healthy.
- The systemd boot catch-up unit referenced a backup script that had never
  existed and a documentation path that did not exist.
- Package version drifted between `pyproject.toml`, `__init__.py` and
  `cli.py`; the version now has a single source.

### Changed

- `hindsight-deploy provision` and `manifest` now use `memory/lifecycle.py`
  (JSON Schema validation, async seed tracking, drift detection) instead of
  the older `memory/provisioner.py`.
- `memory/provisioner.py` and `memory/bank_adapter.py` were removed.
- Remote (non-loopback) API URLs must use HTTPS; loopback HTTP is unchanged.
- The web UI is the upstream Hindsight Control Plane; this project does not
  ship its own.

### Security

- Backup directories `0700`, artifacts and sidecars `0600`.
- Remote plain-HTTP API endpoints are rejected unless explicitly opted in.
- Authentication is pluggable via `AuthAdapter` (`BearerTokenAuth`,
  `ApiKeyAuth`).

[Unreleased]: https://github.com/BryanTianjx/HindsightDeploy/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/BryanTianjx/HindsightDeploy/releases/tag/v0.3.0
