"""Audit P2-8 / P2-9: evidence integrity, hardware baseline, config recommendation.

These tests cover the two audit findings this branch owns:

* **P2-8 (性能配置缺少跨硬件自动基线)** — the hardware baseline report must
  classify a machine as *below / at / above* the tuning baseline, and the
  configuration recommendation must **only report**: it must never write
  the ``.env``.
* **P2-9 (Evidence 与 Audit 的完整性)** — the audit log's hash chain must
  detect a tampered record, the chain must stay valid when records are
  appended, and the evidence files must be private (0600 file / 0700
  directory).

The hash-chain tamper test is the load-bearing one: if it silently passed,
every other "the log is trustworthy" claim in the audit would be unfounded.
"""
import json
import os
import stat
from pathlib import Path

import pytest

from hindsight_deploy.ops.audit import AuditLog
from hindsight_deploy.ops.evidence import REQUIRED_FIELDS, Evidence, record_hash
from hindsight_deploy.ops.metrics import (
    BASELINE_CPU_CORES,
    BASELINE_MEMORY_BYTES,
    VERDICT_ABOVE,
    VERDICT_AT,
    VERDICT_BELOW,
    combine_quality_and_latency,
    hardware_baseline,
    parse_metrics,
    performance_report,
    recall_latency,
    recommend_configuration,
    token_usage,
)


# ── Audit log: hash chain detects tampering ───────────────────────────

def test_audit_chain_detects_a_tampered_record(tmp_path):
    """Changing one field of one entry must break the chain.

    This is the single most important test in this file: the whole audit
    rests on the claim that the local log is tamper-evident.
    """
    path = tmp_path / "audit.log"
    log = AuditLog(path)
    log.record("backup.created", artifact="/tmp/x.zip")
    log.record("restore.drill", verified=True)
    assert AuditLog(path).verify()["valid"] is True

    lines = path.read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[0])
    entry["action"] = "tampered"
    lines[0] = json.dumps(entry)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = AuditLog(path).verify()
    assert result["valid"] is False
    assert result["broken_at"] == 0
    assert "mismatch" in result["reason"]


def test_audit_chain_detects_a_removed_entry(tmp_path):
    """Deleting a record in the middle must break the previous_hash link."""
    path = tmp_path / "audit.log"
    log = AuditLog(path)
    log.record("a")
    log.record("b")
    log.record("c")

    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text(lines[0] + "\n" + lines[2] + "\n", encoding="utf-8")

    result = AuditLog(path).verify()
    assert result["valid"] is False
    assert "previous_hash" in result["reason"]


def test_audit_chain_detects_a_truncated_tail(tmp_path):
    """Removing the most recent entries must be detected.

    A forward-only chain verifies happily after the tail is removed — the
    surviving prefix is a perfectly valid chain. The anchor file is what
    makes the deletion visible.
    """
    path = tmp_path / "audit.log"
    log = AuditLog(path)
    log.record("a")
    log.record("b")
    log.record("c")

    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text(lines[0] + "\n", encoding="utf-8")

    result = AuditLog(path).verify()
    assert result["valid"] is False
    assert "removed" in result["reason"] or "truncat" in result["reason"]


def test_audit_chain_detects_a_replaced_head(tmp_path):
    """Rewriting the whole log (recomputing every hash) must be detected.

    This is the attack the anchor exists for: an attacker who edits the
    first entry can recompute that entry's hash and every following one,
    producing a chain that is internally perfect. Only the anchor — which
    lives outside the log — still holds the original head hash.
    """
    path = tmp_path / "audit.log"
    log = AuditLog(path)
    log.record("a")
    log.record("b")

    # Forge a new, internally consistent log with the same shape.
    forger = AuditLog(tmp_path / "forged.log")
    forger.record("forged-first")
    forger.record("forged-second")
    path.write_text((tmp_path / "forged.log").read_text(encoding="utf-8"), encoding="utf-8")

    result = AuditLog(path).verify()
    assert result["valid"] is False
    assert "anchor" in result["reason"]


def test_audit_chain_detects_a_wholesale_rewrite(tmp_path):
    """Editing the head and recomputing the whole chain must be detected."""
    import hashlib

    path = tmp_path / "audit.log"
    log = AuditLog(path)
    log.record("a")
    log.record("b")

    lines = path.read_text(encoding="utf-8").splitlines()
    entries = [json.loads(line) for line in lines]
    entries[0]["action"] = "forged-action"

    # Recompute the chain so the log is internally consistent again.
    previous = "0" * 64
    for entry in entries:
        entry["previous_hash"] = previous
        payload = json.dumps({k: v for k, v in entry.items() if k != "entry_hash"},
                             sort_keys=True, ensure_ascii=False, default=str)
        previous = hashlib.sha256((previous + payload).encode("utf-8")).hexdigest()
        entry["entry_hash"] = previous
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    # The chain alone now verifies — only the anchor catches it.
    result = AuditLog(path).verify()
    assert result["valid"] is False
    assert "anchor" in result["reason"]


def test_audit_chain_stays_valid_when_records_are_appended(tmp_path):
    """Appending must not invalidate the chain."""
    path = tmp_path / "audit.log"
    log = AuditLog(path)
    log.record("a")
    log.record("b")
    assert log.verify()["valid"] is True

    log.record("c")
    result = log.verify()
    assert result["valid"] is True
    assert result["entries"] == 3


def test_audit_record_carries_actor_inputs_and_verification(tmp_path):
    """An entry must record who acted, on what, and with which result."""
    log = AuditLog(tmp_path / "audit.log")
    entry = log.record("restore.drill", actor="alice",
                       inputs={"artifact": "/tmp/x.zip"},
                       outcome="verified", verified=True)
    assert entry["actor"] == "alice"
    assert entry["inputs"] == {"artifact": "/tmp/x.zip"}
    assert entry["outcome"] == "verified"
    assert entry["verified"] is True
    assert entry["timestamp"]
    assert entry["action"] == "restore.drill"


def test_audit_record_keeps_the_legacy_keyword_call_style(tmp_path):
    """The original ``record(action, **fields)`` style must still work."""
    log = AuditLog(tmp_path / "audit.log")
    entry = log.record("backup.created", artifact="/tmp/x.zip", verified=True)
    assert entry["artifact"] == "/tmp/x.zip"
    assert entry["verified"] is True
    assert log.verify()["valid"] is True


def test_audit_log_and_anchor_are_private(tmp_path):
    """The log, its anchor and the state directory must be private."""
    directory = tmp_path / "state"
    directory.mkdir()
    log = AuditLog(directory / "audit.log")
    log.record("a")

    assert stat.S_IMODE(os.stat(log.path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(log.anchor_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700


def test_audit_summary_reports_state(tmp_path):
    log = AuditLog(tmp_path / "audit.log")
    log.record("a", actor="alice")
    log.record("b", actor="bob")
    summary = log.summary()
    assert summary["valid"] is True
    assert summary["entries"] == 2
    assert summary["actors"] == ["alice", "bob"]
    assert summary["first_action"] == "a"
    assert summary["last_action"] == "b"


def test_audit_warns_when_the_anchor_is_missing(tmp_path):
    """A missing anchor weakens the guarantee — it must be reported."""
    path = tmp_path / "audit.log"
    log = AuditLog(path)
    log.record("a")
    log.record("b")
    log.anchor_path.unlink()

    result = AuditLog(path).verify()
    assert result["valid"] is True  # the chain itself is intact
    assert "anchor file is missing" in result.get("warning", "")


def test_audit_records_a_verification_outcome(tmp_path):
    """The audit asked for the verification result to be part of the record."""
    log = AuditLog(tmp_path / "audit.log")
    log.record("restore.drill", actor="alice", inputs={"artifact": "x.zip"},
               outcome="verified", verified=True)
    entry = log.entries()[0]
    assert entry["verified"] is True
    assert entry["outcome"] == "verified"


# ── Evidence: schema, permissions, tamper detection ────────────────────

def test_evidence_record_has_the_required_schema_fields(tmp_path):
    """Every record must carry actor / time / inputs / verification."""
    evidence = Evidence(tmp_path / "evidence")
    record = evidence.build("health", "passed", actor="alice",
                            inputs={"mode": "basic"},
                            verification={"checks": 3, "failed": 0})
    for field in REQUIRED_FIELDS:
        assert field in record, f"evidence record is missing {field}"
    assert record["actor"] == "alice"
    assert record["inputs"] == {"mode": "basic"}
    assert record["verification"]["checks"] == 3
    assert record["generated_at"]


def test_evidence_file_is_0600_and_directory_is_0700(tmp_path):
    """Evidence holds deployment detail: file 0600, directory 0700."""
    directory = tmp_path / "evidence"
    evidence = Evidence(directory)
    path = evidence.write(evidence.build("health", "passed"))

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700


def test_evidence_directory_is_tightened_when_it_already_exists(tmp_path):
    """A directory created earlier with a wide mode must not stay wide."""
    directory = tmp_path / "evidence"
    directory.mkdir(mode=0o755)
    os.chmod(directory, 0o755)
    evidence = Evidence(directory)
    evidence.write(evidence.build("health", "passed"))
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700


def test_evidence_detects_a_modified_record(tmp_path):
    """A record edited after the fact must fail its content hash."""
    evidence = Evidence(tmp_path / "evidence")
    path = evidence.write(evidence.build("health", "passed", actor="alice"))

    assert evidence.verify(path)["valid"] is True

    record = json.loads(path.read_text(encoding="utf-8"))
    record["outcome"] = "failed"
    path.write_text(json.dumps(record), encoding="utf-8")

    result = evidence.verify(path)
    assert result["valid"] is False
    assert "record_hash mismatch" in result["reason"]


def test_evidence_record_hash_ignores_only_its_own_field():
    """The content hash must not cover itself."""
    record = {"operation": "x", "outcome": "ok"}
    first = record_hash(record)
    record["record_hash"] = first
    assert record_hash(record) == first


# ── P2-8: hardware baseline ───────────────────────────────────────────

def test_hardware_baseline_detects_a_machine_below_the_baseline():
    """A 2 vCPU / 4 GiB machine is below the 4 vCPU / 8 GiB baseline."""
    report = hardware_baseline(cpu_cores=2, memory_total_bytes=4 * 1024 ** 3)

    assert report["verdict"] == VERDICT_BELOW
    assert report["baseline"]["cpu_cores"] == BASELINE_CPU_CORES
    assert report["baseline"]["memory_bytes"] == BASELINE_MEMORY_BYTES
    verdicts = {r["resource"]: r["verdict"] for r in report["resources"]}
    assert verdicts["cpu_cores"] == VERDICT_BELOW
    assert verdicts["memory_total"] == VERDICT_BELOW


def test_hardware_baseline_detects_a_machine_at_the_baseline():
    """A 4 vCPU / 8 GiB machine is exactly at the measured baseline."""
    report = hardware_baseline(cpu_cores=4, memory_total_bytes=8 * 1024 ** 3)

    assert report["verdict"] == VERDICT_AT
    verdicts = {r["resource"]: r["verdict"] for r in report["resources"]}
    assert verdicts["cpu_cores"] == VERDICT_AT
    assert verdicts["memory_total"] == VERDICT_AT


def test_hardware_baseline_detects_a_machine_above_the_baseline():
    """A 16 vCPU / 32 GiB machine is above the baseline."""
    report = hardware_baseline(cpu_cores=16, memory_total_bytes=32 * 1024 ** 3)

    assert report["verdict"] == VERDICT_ABOVE
    verdicts = {r["resource"]: r["verdict"] for r in report["resources"]}
    assert verdicts["cpu_cores"] == VERDICT_ABOVE
    assert verdicts["memory_total"] == VERDICT_ABOVE


def test_hardware_baseline_reports_unknown_when_it_cannot_read_the_host(monkeypatch):
    """Unreadable hardware must be reported as unknown, never guessed."""
    monkeypatch.setattr("hindsight_deploy.ops.metrics.detect_cpu_cores", lambda: None)
    monkeypatch.setattr("hindsight_deploy.ops.metrics.detect_memory_total_bytes", lambda: None)

    report = hardware_baseline()

    assert report["verdict"] == "unknown"
    assert all(r["verdict"] == "unknown" for r in report["resources"])


def test_hardware_baseline_reads_the_real_host_without_raising():
    """The detection must work on the real machine (no psutil)."""
    report = hardware_baseline()
    assert report["verdict"] in {VERDICT_BELOW, VERDICT_AT, VERDICT_ABOVE, "unknown"}
    assert report["measured"]["sources"]["cpu_cores"].startswith("os.cpu_count")
    assert "/proc/meminfo" in report["measured"]["sources"]["memory_total_bytes"]


# ── P2-8: configuration recommendation is advisory only ───────────────

def test_recommendation_returns_values_without_writing_any_file(tmp_path):
    """The recommendation must not touch the .env it was shown.

    The audit asks for "配置推荐与回滚" but changing a live deployment's
    configuration is outside the toolkit's authority: the recommendation
    reports, it never applies.
    """
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HINDSIGHT_API_RERANKER_MAX_CANDIDATES=150\n"
        "HINDSIGHT_API_LLM_MAX_CONCURRENT=8\n",
        encoding="utf-8",
    )
    before = env_file.read_bytes()
    before_mtime = env_file.stat().st_mtime_ns

    report = recommend_configuration(cpu_cores=4, memory_total_bytes=8 * 1024 ** 3,
                                     env_path=env_file)

    assert report["applies"] is False
    assert report["writes_files"] is False
    assert env_file.read_bytes() == before
    assert env_file.stat().st_mtime_ns == before_mtime
    # No file was created next to the .env either.
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]


def test_recommendation_covers_the_measured_tuning_knobs():
    """The knobs the project actually measured must be covered."""
    report = recommend_configuration(cpu_cores=4, memory_total_bytes=8 * 1024 ** 3)
    names = {item["env_var"] for item in report["recommendations"]}

    assert "HINDSIGHT_API_RERANKER_MAX_CANDIDATES" in names
    assert "HINDSIGHT_API_RERANKER_LOCAL_BATCH_SIZE" in names
    assert "HINDSIGHT_API_RERANKER_MAX_TOKENS_PER_CANDIDATE" in names
    assert "HINDSIGHT_API_LLM_REASONING_EFFORT" in names
    for item in report["recommendations"]:
        assert item["recommended"]
        assert item["rationale"]


def test_recommendation_at_the_baseline_reproduces_the_measured_values():
    """At the baseline host the recommendation must match the README."""
    report = recommend_configuration(cpu_cores=4, memory_total_bytes=8 * 1024 ** 3)
    values = {item["env_var"]: item["recommended"] for item in report["recommendations"]}

    assert values["HINDSIGHT_API_RERANKER_MAX_CANDIDATES"] == "150"
    assert values["HINDSIGHT_API_RERANKER_LOCAL_BATCH_SIZE"] == "16"
    assert values["HINDSIGHT_API_RERANKER_MAX_TOKENS_PER_CANDIDATE"] == "256"
    assert values["HINDSIGHT_API_LLM_REASONING_EFFORT"] == "none"
    assert values["HINDSIGHT_API_LLM_MAX_CONCURRENT"] == "8"


def test_recommendation_scales_down_on_a_smaller_machine():
    """A weaker host must get a smaller candidate ceiling."""
    weak = recommend_configuration(cpu_cores=2, memory_total_bytes=4 * 1024 ** 3)
    strong = recommend_configuration(cpu_cores=16, memory_total_bytes=32 * 1024 ** 3)

    def candidates(report):
        return next(i["recommended"] for i in report["recommendations"]
                    if i["env_var"] == "HINDSIGHT_API_RERANKER_MAX_CANDIDATES")

    assert int(candidates(weak)) < int(candidates(strong))
    assert weak["hardware_verdict"] == VERDICT_BELOW


def test_recommendation_marks_extrapolated_hardware_as_unmeasured():
    """A host that is not the baseline must not claim measured confidence."""
    report = recommend_configuration(cpu_cores=8, memory_total_bytes=16 * 1024 ** 3)
    confidences = {item["confidence"] for item in report["recommendations"]}
    assert confidences == {"extrapolated"}
    assert any("未经本机实测" in caveat for caveat in report["caveats"])


def test_recommendation_shows_the_current_value_and_the_rollback_path(tmp_path):
    """The report must show what is set now and how to undo a manual change."""
    env_file = tmp_path / ".env"
    env_file.write_text("HINDSIGHT_API_RERANKER_MAX_CANDIDATES=300\n", encoding="utf-8")

    report = recommend_configuration(cpu_cores=4, memory_total_bytes=8 * 1024 ** 3,
                                     env_path=env_file)
    item = next(i for i in report["recommendations"]
                if i["env_var"] == "HINDSIGHT_API_RERANKER_MAX_CANDIDATES")

    assert item["current"] == "300"
    assert item["changed"] is True
    assert report["rollback"]["previous_values"]["HINDSIGHT_API_RERANKER_MAX_CANDIDATES"] == "300"
    assert report["rollback"]["required"] is False


# ── P2-8: latency and token collection (upstream exposure) ─────────────

def test_performance_report_says_so_when_the_upstream_is_unreachable():
    """No server: the report must say "not available", not invent numbers."""
    report = performance_report("http://127.0.0.1:1", timeout=0.5)

    assert report["recall_latency"]["available"] is False
    assert report["token_usage"]["available"] is False
    assert report["recall_latency"]["reason"]
    assert report["token_usage"]["reason"]


def test_performance_report_reads_recall_latency_and_tokens_from_metrics():
    """The upstream exposes both — the report must read them, not fake them."""
    exposition = "\n".join([
        '# HELP hindsight_http_duration_seconds Duration of HTTP requests in seconds',
        'hindsight_http_duration_seconds_bucket{endpoint="/v1/default/banks/{bank_id}'
        '/memories/recall",le="1.0",method="POST"} 0.0',
        'hindsight_http_duration_seconds_bucket{endpoint="/v1/default/banks/{bank_id}'
        '/memories/recall",le="10.0",method="POST"} 1.0',
        'hindsight_http_duration_seconds_bucket{endpoint="/v1/default/banks/{bank_id}'
        '/memories/recall",le="+Inf",method="POST"} 2.0',
        'hindsight_http_duration_seconds_count{endpoint="/v1/default/banks/{bank_id}'
        '/memories/recall",method="POST"} 2.0',
        'hindsight_http_duration_seconds_sum{endpoint="/v1/default/banks/{bank_id}'
        '/memories/recall",method="POST"} 14.0',
        'hindsight_llm_tokens_input_tokens_total{model="m",scope="consolidation"} 1000.0',
        'hindsight_llm_tokens_output_tokens_total{model="m",scope="consolidation"} 200.0',
    ])

    samples = parse_metrics(exposition)

    latency = recall_latency(samples)
    assert latency["available"] is True
    assert latency["requests"] == 2
    assert latency["mean_seconds"] == 7.0
    assert latency["quantiles_seconds"]["p50"] is not None

    usage = token_usage(samples)
    assert usage["available"] is True
    assert usage["totals"]["input_tokens"] == 1000
    assert usage["totals"]["output_tokens"] == 200
    assert usage["by_scope"]["consolidation"]["input_tokens"] == 1000


def test_metric_parser_keeps_labels_that_contain_braces():
    """The upstream route templates contain ``{bank_id}``.

    A label pattern that stops at the first ``}`` silently dropped every
    sample of the recall route — the metric existed but never appeared.
    """
    from hindsight_deploy.ops.metrics import parse_metrics
    line = ('hindsight_http_duration_seconds_count{endpoint="/v1/default/banks/{bank_id}'
            '/memories/recall",method="POST"} 5.0')
    samples = parse_metrics(line)

    assert len(samples) == 1
    assert samples[0].labels["endpoint"] == (
        "/v1/default/banks/{bank_id}/memories/recall")
    assert samples[0].labels["method"] == "POST"
    assert samples[0].value == 5.0


@pytest.mark.parametrize("entry", [
    {"operation": "health", "outcome": "passed"},
    {"operation": "backup", "outcome": "failed", "error": "disk full"},
])
def test_evidence_accepts_records_without_the_optional_fields(entry):
    """Optional fields default to empty rather than being required."""
    evidence = Evidence(Path(os.environ.get("TMPDIR", "/tmp")) / "hindsight-evidence-test")
    record = evidence.build(**entry)
    assert record["actor"] == ""
    assert record["inputs"] == {}
    assert record["verification"] == {}
    assert record["record_hash"]


# ── P2-8: recall quality and latency weighed together ─────────────────

def test_quality_and_latency_verdict_is_unknown_without_a_quality_measurement():
    """Speed alone is not evidence — without quality the verdict is unknown."""
    report = combine_quality_and_latency(
        None,
        {"quantiles_seconds": {"p50": 3.0}, "reference": {"meets_reference": True}},
        {"totals": {"input_tokens": 10}},
    )
    assert report["verdict"] == "unknown"
    assert report["quality"]["recall_rate"] is None
    assert any("召回质量" in note for note in report["notes"])


def test_quality_and_latency_verdict_is_good_when_quality_holds():
    report = combine_quality_and_latency(
        {"recall_rate": 1.0, "avg_recall_seconds": 8.0},
        {"quantiles_seconds": {"p50": 5.0}, "reference": {"meets_reference": True}},
        {"totals": {"input_tokens": 100, "output_tokens": 20}},
    )
    assert report["verdict"] == "good"
    assert report["quality"]["recall_rate"] == 1.0
    assert report["tokens"]["input"] == 100


def test_quality_and_latency_flags_a_quality_regression():
    """Cutting the candidate ceiling shows up as degraded quality."""
    report = combine_quality_and_latency(
        {"recall_rate": 0.833, "avg_recall_seconds": 4.0},
        {"quantiles_seconds": {"p50": 2.0}, "reference": {"meets_reference": True}},
        {"totals": {}},
    )
    assert report["verdict"] == "quality_degraded"
    assert any("牺牲" in note or "损失" in note for note in report["notes"])


def test_quality_and_latency_flags_high_latency_with_intact_quality():
    report = combine_quality_and_latency(
        {"recall_rate": 1.0},
        {"quantiles_seconds": {"p50": 40.0}, "reference": {"meets_reference": False}},
        {"totals": {}},
    )
    assert report["verdict"] == "quality_ok_latency_high"
    assert report["latency"]["meets_reference"] is False
