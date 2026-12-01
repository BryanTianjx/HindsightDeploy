"""Tests for the state-file hardening (P2-6) and the client probe gates (P2-7).

Two groups:

* **State file security** — the provisioning state directory is 0700, the
  state file and the lock file are 0600, and they stay that way no matter
  what the process umask is. The temporary file is created with 0600 *at
  creation time* (never "written first, chmod'ed later"), an existing
  wide-permission directory is tightened, and a corrupt state file produces
  an actionable recovery message.

* **Client probe gates** — ``validate_client`` is read-only by default:
  it never calls ``retain``. The write probe does, and the cleanup probe
  retires the probe memories it wrote (soft delete — the upstream API has
  no per-id hard delete).

Nothing here touches the real ``~/.hindsight`` directory, a live container
or the docker stack: every test works on ``tmp_path``.
"""
import json
import os
import stat
from pathlib import Path

import pytest

from hindsight_deploy.memory.lifecycle import (
    ManifestError,
    SEED_SUBMISSION_TTL_SECONDS,
    load_state,
    provision,
    save_state,
    seed_refresh,
    state_lock,
)
from hindsight_deploy.clients.validation import (
    PROBE_TAG,
    ProbeMode,
    cleanup_probe_memories,
    validate_client,
)


# ── helpers ────────────────────────────────────────────────────────────

def _mode(path: Path) -> int:
    """Permission bits of *path* (no file-type bits)."""
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def open_umask():
    """Run a test with a permissive umask (0).

    With umask 0 every file created through the plain ``open()`` /
    ``write_text()`` path ends up 0666 and every directory 0777. A test that
    still observes 0600/0700 therefore proves the code sets the mode
    explicitly instead of relying on the ambient umask.
    """
    previous = os.umask(0)
    try:
        yield
    finally:
        os.umask(previous)


# ── P2-6: state directory / file permissions ───────────────────────────

def test_state_directory_and_files_are_private_regardless_of_umask(tmp_path, open_umask):
    """P2-6: state dir 0700, state file 0600, lock file 0600 — even with
    umask 0 (which would otherwise yield 0777/0666)."""
    state = tmp_path / "nested" / "provisioning-state.json"
    save_state({"version": 2, "seeds": {}}, state)
    assert _mode(state.parent) == 0o700
    assert _mode(state) == 0o600

    with state_lock(state):
        pass
    lock = state.with_suffix(state.suffix + ".lock")
    assert lock.is_file()
    assert _mode(lock) == 0o600
    assert _mode(lock.parent) == 0o700


def test_tmp_file_is_created_with_0600_before_any_content_is_written(tmp_path, monkeypatch):
    """P2-6: the temporary file must never exist with the ambient umask.

    The old implementation wrote the file first and chmod'ed it afterwards,
    leaving a window in which the seed metadata was world-readable. The
    proof here is twofold: the file is *created* with mode 0600 (os.open is
    called with that mode) and it still is 0600 at the moment it is
    atomically renamed over the state file.
    """
    state = tmp_path / "state.json"
    observed = {}

    real_open = os.open

    def recording_open(path, flags, mode=0o777, **kwargs):
        observed.setdefault("create_modes", []).append(mode)
        return real_open(path, flags, mode, **kwargs)

    real_replace = os.replace

    def recording_replace(src, dst):
        # At this instant the temp file exists and holds the payload.
        observed["tmp_mode_during_write"] = _mode(Path(src))
        observed["tmp_exists"] = Path(src).exists()
        return real_replace(src, dst)

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(os, "replace", recording_replace)

    save_state({"version": 2, "seeds": {}}, state)

    assert observed["create_modes"], "save_state must create the temp file via os.open"
    assert 0o600 in observed["create_modes"], (
        f"expected a 0600 os.open, got {observed['create_modes']}")
    assert observed["tmp_exists"] is True
    assert observed["tmp_mode_during_write"] == 0o600


def test_existing_wide_permission_state_directory_is_tightened(tmp_path):
    """P2-6: a state directory created earlier with a wider mode must not
    keep exposing memory metadata to every account on the host."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    os.chmod(state_dir, 0o755)
    assert _mode(state_dir) == 0o755

    state = state_dir / "provisioning-state.json"
    save_state({"version": 2, "seeds": {}}, state)
    assert _mode(state_dir) == 0o700

    # The lock path tightens the same directory.
    os.chmod(state_dir, 0o777)
    with state_lock(state):
        pass
    assert _mode(state_dir) == 0o700


def test_shared_system_directory_is_never_tightened(tmp_path):
    """P2-6 safety: the hardening must not chmod a directory the toolkit
    does not own.

    ``hindsight-memory provision --state-file /tmp/x.json`` would otherwise
    chmod ``/tmp`` to 0700 and lock every other account on the host out of
    it. A shared system directory is created but left alone.
    """
    import tempfile
    shared = Path(tempfile.gettempdir()).resolve()
    before = _mode(shared)
    state = shared / "hindsight-deploy-state-probe.json"
    try:
        save_state({"version": 2, "seeds": {}}, state)
        assert _mode(shared) == before, "a shared temp directory must not be tightened"
        # The state *file* is still private, which is what matters.
        assert _mode(state) == 0o600
    finally:
        for leftover in (state, state.with_suffix(state.suffix + ".lock")):
            try:
                leftover.unlink()
            except OSError:
                pass


def test_state_file_permissions_are_tightened_even_if_previously_wide(tmp_path):
    """P2-6: an existing state file with loose permissions is re-written
    privately by the next save."""
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"version": 2, "seeds": {}}))
    os.chmod(state, 0o644)
    save_state({"version": 2, "seeds": {"b": {}}}, state)
    assert _mode(state) == 0o600


def test_corrupt_state_file_gives_an_actionable_recovery_message(tmp_path):
    """P2-6: a corrupt state file must say what to do, not just that it is
    broken."""
    state = tmp_path / "state.json"
    state.write_text("{ this is not json")
    with pytest.raises(ManifestError) as excinfo:
        load_state(state)
    message = str(excinfo.value)
    assert "Invalid state file" in message
    assert str(state) in message, "the message must point at the offending file"
    assert "recovery" in message.lower()
    assert "backup" in message.lower(), "the message must offer a restore path"
    assert "delete" in message.lower(), "the message must offer a rebuild path"


def test_invalid_state_structure_gives_an_actionable_recovery_message(tmp_path):
    """A structurally wrong (but parseable) state file is reported with the
    same recovery guidance."""
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"version": 2, "seeds": ["not", "a", "dict"]}))
    with pytest.raises(ManifestError) as excinfo:
        load_state(state)
    message = str(excinfo.value)
    assert "Invalid state structure" in message
    assert str(state) in message
    assert "backup" in message.lower()


def test_save_state_keeps_atomic_replace_semantics(tmp_path, monkeypatch):
    """P2-6: the state file is still replaced atomically — the temp file
    never becomes the state file in place."""
    state = tmp_path / "state.json"
    save_state({"version": 2, "seeds": {"a": 1}}, state)
    seen = {}
    real_replace = os.replace

    def recording_replace(src, dst):
        seen["src"] = str(src)
        seen["dst"] = str(dst)
        seen["src_is_state"] = Path(src) == Path(dst)
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", recording_replace)
    save_state({"version": 2, "seeds": {"a": 2}}, state)
    assert seen["src_is_state"] is False
    assert seen["dst"] == str(state)
    assert load_state(state)["seeds"] == {"a": 2}


def test_no_temp_file_is_left_behind_after_a_failed_save(tmp_path, monkeypatch):
    """A failed write must not leave a temp file with the payload lying in
    the state directory."""
    state = tmp_path / "state.json"
    save_state({"version": 2, "seeds": {}}, state)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        save_state({"version": 2, "seeds": {"a": 1}}, state)

    leftovers = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == [], f"temp files left behind: {leftovers}"


# ── P2-4: provisioning state machine ───────────────────────────────────

class _StateClient:
    """Minimal API double for the state-machine tests."""

    def __init__(self, op_status="completed"):
        self.op_status = op_status
        self.retain_calls = 0
        self.memories = []

    def is_healthy(self):
        return True

    def bank_ids(self):
        return ["example-project"]

    def get_bank(self, bid):
        return {"bank_id": bid, "mission": "test"}

    def create_bank(self, bid, mission="", disposition=None):
        return {"bank_id": bid, "mission": mission}

    def update_bank(self, bid, mission=""):
        return {"bank_id": bid, "mission": mission}

    def retain(self, bid, content, context="general", tags=None, async_=False):
        self.retain_calls += 1
        self.memories.append(content)
        return {"operation_id": "op-1"}

    def operation(self, bid, op):
        return {"status": self.op_status}

    def count_memories(self, bid):
        return len(self.memories)


def _entry(state, bank_id="example-project"):
    revisions = state["seeds"][bank_id]
    return revisions[list(revisions)[0]]


def test_submitted_entry_resolves_to_completed(tmp_path):
    """P2-4: a submitted seed is polled through its operation_id."""
    state = {"version": 2, "seeds": {"example-project": {"sha1": {
        "status": "submitted", "operation_id": "op-1", "updated_at": "2026-01-01T00:00:00+00:00"}}}}
    seed_refresh(_StateClient("completed"), state)
    assert _entry(state)["status"] == "completed"
    assert "completed_at" in _entry(state)


def test_stuck_submitting_entry_expires_instead_of_remaining_pending(tmp_path):
    """P2-4: a crash between the state write and the retain call leaves a
    ``submitting`` entry behind. It must not stay pending forever."""
    old = "2020-01-01T00:00:00+00:00"
    state = {"version": 2, "seeds": {"example-project": {"sha1": {
        "status": "submitting", "updated_at": old, "submitted_at": old}}}}
    seed_refresh(_StateClient(), state)
    entry = _entry(state)
    assert entry["status"] == "expired"
    assert "expired_at" in entry
    assert entry["error"]


def test_submitted_entry_whose_operation_is_unresolvable_expires(tmp_path):
    """P2-4: an operation the server can no longer resolve must not leave
    the seed pending forever."""
    old = "2020-01-01T00:00:00+00:00"

    class BrokenClient(_StateClient):
        def operation(self, bid, op):
            from hindsight_deploy.memory.api_client import HindsightAPIError
            raise HindsightAPIError("operation not found", 404)

    state = {"version": 2, "seeds": {"example-project": {"sha1": {
        "status": "submitted", "operation_id": "op-1", "updated_at": old}}}}
    seed_refresh(BrokenClient(), state)
    entry = _entry(state)
    assert entry["status"] == "expired"
    assert "last_poll_error" in entry


def test_fresh_submitted_entry_is_not_expired(tmp_path):
    """A submitted entry that is still young keeps waiting for its
    operation — the TTL must not fire early."""
    state = {"version": 2, "seeds": {"example-project": {"sha1": {
        "status": "submitted", "operation_id": "op-1",
        "updated_at": "2026-01-01T00:00:00+00:00"}}}}
    client = _StateClient("running")
    state["seeds"]["example-project"]["sha1"]["updated_at"] = _fresh_timestamp()
    seed_refresh(client, state)
    assert _entry(state)["status"] == "submitted"


def _fresh_timestamp() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def test_expired_seed_is_not_resubmitted_automatically(tmp_path):
    """P2-4: an expired entry means the earlier retain may have landed.
    A blind retry would duplicate memories, so provisioning reports it for
    manual review instead of re-submitting."""
    from hindsight_deploy.memory.lifecycle import load_manifests
    repo = Path(__file__).resolve().parents[1]
    banks = load_manifests(repo / "memory-bank")
    state = tmp_path / "state.json"
    api = _StateClient()
    provision(api, banks, state)

    # Force the entry into the expired state and re-run.
    data = load_state(state)
    entry = _entry(data)
    entry["status"] = "expired"
    entry["updated_at"] = "2020-01-01T00:00:00+00:00"
    save_state(data, state)

    api.retain_calls = 0
    report = provision(api, banks, state)
    assert api.retain_calls == 0, "an expired seed must not be re-submitted"
    assert report.banks[0].seed == "manual_review_required"


def test_seed_submission_ttl_is_a_positive_window():
    assert SEED_SUBMISSION_TTL_SECONDS > 0


# ── P2-7: client validation probe gates ────────────────────────────────

class _ValidationApi:
    """API double that records every write it receives."""

    def __init__(self, memories=None):
        self.retain_calls = []
        self.patches = []
        self.memories = list(memories or [])
        self.tenant = "default"

    # read side
    def health(self):
        return {"status": "healthy"}

    def bank_ids(self):
        return ["PMem"]

    def recall(self, bank_id, query, budget="mid"):
        return {"results": [{"text": "ok"}]}

    def list_memories(self, bank_id, limit=100, offset=0):
        items = self.memories[offset:offset + limit]
        return {"items": items, "total": len(self.memories)}

    # write side
    def retain(self, bank_id, content, context="general", tags=None, async_=False):
        self.retain_calls.append((bank_id, content, tags))
        return {"operation_id": "op-1"}

    def _request(self, method, path, payload=None, timeout=None):
        self.patches.append((method, path, payload))
        return {"ok": True}


@pytest.fixture
def wired_client(monkeypatch):
    """Wire validate_client to the doubles: no network, no real API."""
    api = _ValidationApi()

    class _Adapter:
        def verify(self):
            return {"ok": True}

    monkeypatch.setattr(
        "hindsight_deploy.clients.adapters.get_adapter",
        lambda name, url="": _Adapter())
    monkeypatch.setattr(
        "hindsight_deploy.clients.validation.HindsightClient",
        lambda **kwargs: api)
    monkeypatch.setattr(
        "hindsight_deploy.clients.validation.mcp_handshake",
        lambda url: "session-123")
    monkeypatch.setattr(
        "hindsight_deploy.clients.validation.mcp_tools",
        lambda url, session_id: ["retain", "recall"])
    return api


def test_validate_client_is_read_only_by_default(wired_client):
    """P2-7: the default validation run must not write anything."""
    result = validate_client("hermes", "http://127.0.0.1:8888")
    assert wired_client.retain_calls == [], (
        "default validation must not retain a probe memory")
    assert wired_client.patches == []
    retain_stage = [s for s in result.stages if s.name == "retain"][0]
    assert retain_stage.ok is True
    assert retain_stage.evidence["wrote"] is False
    assert retain_stage.evidence["probe_mode"] == ProbeMode.READ_ONLY.value


def test_validate_client_read_only_mode_never_writes(wired_client):
    """Explicitly asking for read-only behaves like the default."""
    validate_client("hermes", "http://127.0.0.1:8888",
                    probe_mode=ProbeMode.READ_ONLY)
    assert wired_client.retain_calls == []


def test_write_probe_mode_retains_a_tagged_probe(wired_client):
    """P2-7: the write probe writes exactly one tagged probe memory."""
    result = validate_client("hermes", "http://127.0.0.1:8888",
                              probe_mode=ProbeMode.WRITE)
    assert len(wired_client.retain_calls) == 1
    bank, content, tags = wired_client.retain_calls[0]
    assert bank == "PMem"
    assert PROBE_TAG in (tags or [])
    retain_stage = [s for s in result.stages if s.name == "retain"][0]
    assert retain_stage.evidence["wrote"] is True


def test_write_probe_accepts_the_string_mode(wired_client):
    """The mode can be given as a plain string (CLI passes an enum, but the
    public helper must accept both)."""
    validate_client("hermes", "http://127.0.0.1:8888", probe_mode="write")
    assert len(wired_client.retain_calls) == 1


def test_legacy_skip_write_test_flag_forces_read_only(wired_client):
    """The legacy ``skip_write_test=True`` still means "do not write", even
    when a write mode was requested."""
    validate_client("hermes", "http://127.0.0.1:8888",
                    probe_mode=ProbeMode.WRITE, skip_write_test=True)
    assert wired_client.retain_calls == []


def test_legacy_skip_write_test_defaults_to_read_only(wired_client):
    """Calling with only the legacy flag never writes."""
    validate_client("hermes", "http://127.0.0.1:8888", skip_write_test=True)
    assert wired_client.retain_calls == []


def test_cleanup_probes_retires_only_probe_memories(wired_client):
    """P2-7: cleanup soft-deletes the probe memories and leaves user
    memories alone."""
    wired_client.memories = [
        {"id": "m-probe-1", "fact_type": "world", "tags": [PROBE_TAG],
         "text": "hindsight-deploy connectivity probe abc"},
        {"id": "m-user", "fact_type": "world", "tags": ["user-tag"],
         "text": "a real user memory"},
    ]
    result = validate_client("hermes", "http://127.0.0.1:8888",
                              probe_mode=ProbeMode.CLEANUP)
    assert len(wired_client.patches) == 1
    method, path, payload = wired_client.patches[0]
    assert method == "PATCH"
    assert path.endswith("/memories/m-probe-1")
    assert payload["state"] == "invalidated"
    cleanup_stage = [s for s in result.stages if s.name == "cleanup"][0]
    assert cleanup_stage.ok is True
    assert cleanup_stage.evidence["invalidated"] == ["m-probe-1"]
    assert "m-user" not in str(wired_client.patches)


def test_cleanup_probes_reports_a_failure_without_raising(wired_client):
    """A failing retirement is reported, not swallowed and not fatal."""
    from hindsight_deploy.memory.api_client import HindsightAPIError

    def failing_request(method, path, payload=None, timeout=None):
        raise HindsightAPIError("server said no", 500)

    wired_client._request = failing_request
    wired_client.memories = [
        {"id": "m-probe-1", "fact_type": "world", "tags": [PROBE_TAG],
         "text": "hindsight-deploy connectivity probe abc"},
    ]
    result = validate_client("hermes", "http://127.0.0.1:8888",
                              probe_mode=ProbeMode.CLEANUP)
    cleanup_stage = [s for s in result.stages if s.name == "cleanup"][0]
    assert cleanup_stage.ok is False
    assert cleanup_stage.evidence["errors"]


def test_cleanup_probes_skips_derived_observations(wired_client):
    """Only raw facts (world/experience) can be curated; a derived
    observation is left to the server's recomputation."""
    wired_client.memories = [
        {"id": "m-obs", "fact_type": "observation", "tags": [PROBE_TAG],
         "text": "hindsight-deploy connectivity probe abc"},
    ]
    summary = cleanup_probe_memories(wired_client, "PMem")
    assert summary["skipped"] == ["m-obs"]
    assert wired_client.patches == []


def test_cleanup_probes_on_a_bank_without_probes_is_a_no_op(wired_client):
    """Cleanup of a clean bank succeeds without touching anything."""
    wired_client.memories = [
        {"id": "m-user", "fact_type": "world", "tags": ["user-tag"],
         "text": "a real user memory"},
    ]
    summary = cleanup_probe_memories(wired_client, "PMem")
    assert summary["found"] == 0
    assert summary["invalidated"] == []
    assert wired_client.patches == []
