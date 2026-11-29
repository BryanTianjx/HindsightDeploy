import json
from pathlib import Path
import pytest
from hindsight_deploy.memory.lifecycle import (
    ManifestError, STATE_VERSION, drift, load_manifests, load_state, provision, save_state,
)

ROOT=Path(__file__).resolve().parents[1]
MANIFESTS=ROOT/"memory-bank"

class FakeClient:
    def __init__(self): self.banks={}; self.memories={}; self.retain_calls=0
    def is_healthy(self): return True
    def bank_ids(self): return list(self.banks)
    def get_bank(self,bid):
        if bid not in self.banks:
            from hindsight_deploy.memory.api_client import HindsightAPIError
            raise HindsightAPIError("missing",404)
        return dict(self.banks[bid])
    def create_bank(self,bid,mission="",disposition=None):
        self.banks[bid]={"bank_id":bid,"mission":mission}; return dict(self.banks[bid])
    def update_bank(self,bid,mission=""): self.banks[bid]["mission"]=mission
    def retain(self,bid,content,context="general",tags=None,async_=False):
        self.retain_calls+=1; self.memories.setdefault(bid,[]).append(content); return {"operation_id":"op-1"}
    def operation(self,bid,op): return {"status":"completed"}
    def count_memories(self,bid): return len(self.memories.get(bid,[]))

def test_manifest_schema_and_seed_path():
    banks=load_manifests(MANIFESTS)
    assert [b.bank_id for b in banks]==["example-project"]
    assert banks[0].seed_path.name=="seed.md"

def test_schema_rejects_unsafe_bank_id(tmp_path):
    folder=tmp_path/"bad"; folder.mkdir()
    data=json.loads((MANIFESTS/"default/manifest.json").read_text())
    data["bank_id"]="../unsafe"
    (folder/"manifest.json").write_text(json.dumps(data))
    (folder/"seed.md").write_text("seed")
    (tmp_path/"manifest.schema.json").write_text((MANIFESTS/"manifest.schema.json").read_text())
    with pytest.raises(ManifestError): load_manifests(tmp_path)

def test_provision_is_idempotent_per_seed_revision(tmp_path):
    api=FakeClient(); state=tmp_path/"state.json"; banks=load_manifests(MANIFESTS)
    first=provision(api,banks,state)
    second=provision(api,banks,state)
    assert first.banks[0].creation=="created"
    assert second.banks[0].creation=="existing"
    assert second.banks[0].seed=="skipped"
    assert api.retain_calls==1
    assert load_state(state)["version"]==STATE_VERSION

def test_drift_reports_missing_and_mission_difference():
    api=FakeClient(); banks=load_manifests(MANIFESTS)
    assert drift(api,banks)[0]["drift"][0]["field"]=="bank"
    api.create_bank(banks[0].bank_id,"wrong")
    assert drift(api,banks)[0]["drift"][0]["field"]=="mission"

def test_retain_without_operation_id_is_unknown_not_stuck(tmp_path):
    """MEM-04: API accepts the request but gives no operation_id -> the seed
    must land in `unknown` (manual_review_required), not a `submitted` state
    that seed_refresh can never resolve."""
    class NoOpClient(FakeClient):
        def retain(self,bid,content,context="general",tags=None,async_=False):
            self.retain_calls+=1; self.memories.setdefault(bid,[]).append(content)
            return {"status":"accepted"}  # no operation_id
    api=NoOpClient(); state=tmp_path/"state.json"; banks=load_manifests(MANIFESTS)
    report=provision(api,banks,state)
    assert report.banks[0].seed=="manual_review_required"
    entry=load_state(state)["seeds"]["example-project"]
    sha=list(entry)[0]
    assert entry[sha]["status"]=="unknown"

def test_state_lock_serializes_writers(tmp_path):
    """MEM-03/06: concurrent provisions must not interleave their seed state."""
    import threading, time
    from hindsight_deploy.memory.lifecycle import state_lock
    state=tmp_path/"state.json"; active=[0]; peak=[0]; guard=threading.Lock()
    def w():
        with state_lock(state):
            with guard:
                active[0]+=1; peak[0]=max(peak[0],active[0])
            time.sleep(0.05)
            with guard:
                active[0]-=1
    ts=[threading.Thread(target=w) for _ in range(4)]
    for t in ts: t.start()
    for t in ts: t.join()
    assert peak[0]==1, f"peak concurrent holders = {peak[0]} (want 1)"

def test_v1_state_is_migrated_without_losing_history(tmp_path):
    """MEM-05: a v1 state file migrates to the current version and the old
    flat seed entry is preserved under its digest key."""
    state=tmp_path/"state.json"
    state.write_text(json.dumps({
        "version": 1,
        "seeds": {"example-project": {
            "template_sha256": "abc123",
            "seeded_at": "2026-01-01T00:00:00+0000",
            "seeded_facts": 1,
        }},
    }))
    migrated = load_state(state)
    assert migrated["version"] == STATE_VERSION
    entry = migrated["seeds"]["example-project"]["abc123"]
    assert entry["template_sha256"] == "abc123"
    assert entry["seeded_facts"] == 1

def test_drift_reports_manifest_field_boundary():
    """MEM-07: the drift report must state which fields the server manages
    and which are local-only governance metadata."""
    api=FakeClient(); banks=load_manifests(MANIFESTS)
    row = drift(api, banks)[0]
    assert "mission" in row["server_managed_fields"]
    assert "ownership" in row["unmanaged_manifest_fields"]
    assert "recording_policy" in row["unmanaged_manifest_fields"]
