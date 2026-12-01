"""Metrics Adapter: read the server's Prometheus endpoint.

The audit listed a Metrics Adapter under Observability. Hindsight already
exposes a Prometheus endpoint (``/metrics``), so this adapter does not
re-invent metrics — it surfaces the ones that matter for operating the
deployment and provides a readiness summary that other tooling can consume.

Audit finding P2-8 ("性能配置缺少跨硬件自动基线") asks for more than a
metric dump. The 2026-11-30 CPU tuning in this repository was measured on
**one** machine (4 vCPU / 8 GiB) and cannot be assumed optimal everywhere.
This module therefore also answers three questions the audit raises:

1. *What hardware is this?* — :func:`hardware_baseline` reports the measured
   CPU cores / memory of the host next to the documented tuning baseline and
   says whether this machine is **below / at / above** it.
2. *What should the configuration be?* — :func:`recommend_configuration`
   derives recommended values for the knobs the project actually measured
   (``HINDSIGHT_API_RERANKER_MAX_CANDIDATES``,
   ``HINDSIGHT_API_RERANKER_LOCAL_BATCH_SIZE``,
   ``HINDSIGHT_API_RERANKER_MAX_TOKENS_PER_CANDIDATE``,
   ``reasoning_effort``, LLM concurrency, …). It is **advisory only**: it
   returns values, it never writes ``.env`` or any other file. Changing a
   live deployment's configuration is outside the toolkit's authority.
3. *What did it actually cost?* — :func:`recall_latency` and
   :func:`token_usage` read the recall latency histogram and the LLM token
   counters the upstream server really exposes (verified against a live
   1.3.0 server). Nothing here is synthesised: if a number is not exposed
   upstream it is reported as unavailable, never estimated.

Hardware facts come from the standard library only (``os.cpu_count``,
``os.sched_getaffinity``, ``/proc/meminfo``) — no ``psutil``.
"""
from __future__ import annotations

import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Metric families worth surfacing for operations, with a friendly label.
# Names match the upstream Hindsight /metrics exposition (verified against a
# live 1.3.0 server).
INTERESTING = {
    "hindsight_llm_calls_total": "LLM 调用次数",
    "hindsight_llm_duration_seconds": "LLM 调用延迟",
    "hindsight_llm_tokens_input_tokens_total": "LLM 输入 token",
    "hindsight_llm_tokens_output_tokens_total": "LLM 输出 token",
    "hindsight_llm_tokens_cached_input_tokens_total": "LLM 缓存命中 token",
    "hindsight_http_requests_total": "HTTP 请求数",
    "hindsight_http_duration_seconds": "HTTP 延迟",
    "hindsight_operation_operations_total": "异步操作数",
    "hindsight_operation_duration_seconds": "异步操作耗时",
    "hindsight_retain_documents_total": "写入文档数",
    "hindsight_retain_phase_calls_total": "retain 阶段调用",
    "hindsight_retain_phase_duration_seconds": "retain 阶段耗时",
    "hindsight_recall_phase_duration_seconds": "recall 阶段耗时",
    "hindsight_consolidation_batch_failures_calls_total": "consolidation 批次失败",
    "hindsight_db_pool_size": "数据库连接池大小",
    "hindsight_db_pool_waiting": "数据库连接池等待数",
    "hindsight_process_memory_bytes": "进程内存",
    "hindsight_process_threads": "进程线程数",
}

# ── P2-8: the tuning baseline the project actually measured ────────────
# README "性能调优（可选）" section, measured 2026-11-30 on a 4 vCPU / 8 GiB
# host with sensenova-6.8-flash-lite + a local hs-rerank-1 reranker.
BASELINE_CPU_CORES = 4
BASELINE_MEMORY_BYTES = 8 * 1024 ** 3
BASELINE_SOURCE = (
    "README『性能调优（可选）』实测节（2026-11-30，4 vCPU / 8 GiB，"
    "sensenova-6.8-flash-lite + 本地 hs-rerank-1）"
)

# Reference point for recall latency: same measurement run, after the
# reranker knobs were applied (recall 49s -> 10s, rerank phase 76.9s -> 9.2s).
# It is a single-workload observation, not a general SLO.
REFERENCE_RECALL_P50_SECONDS = 10.0
REFERENCE_RECALL_SOURCE = "README 实测：开启三项 reranker 调优后 recall 49s→10s（单次工作负载观测值，非 SLO）"

VERDICT_BELOW = "below_baseline"
VERDICT_AT = "at_baseline"
VERDICT_ABOVE = "above_baseline"
VERDICT_UNKNOWN = "unknown"

RECOMMENDATION_VERSION = "1.0"

_NAME = re.compile(r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)")


@dataclass
class MetricSample:
    name: str
    labels: Dict[str, str] = field(default_factory=dict)
    value: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "labels": self.labels, "value": self.value}


def _split_labels(text: str) -> Dict[str, str]:
    """Parse a Prometheus label set into a dict.

    The label values may themselves contain braces and commas — the upstream
    route templates do exactly that (``endpoint="/v1/default/banks/{bank_id}
    /memories/recall"``). Splitting on the first ``=`` of each *pair* and
    treating a comma as a separator only outside a quoted value keeps such
    labels intact.
    """
    labels: Dict[str, str] = {}
    current: List[str] = []
    in_quotes = False
    escaped = False
    for char in text:
        if escaped:
            current.append(char)
            escaped = False
            continue
        if char == "\\":
            current.append(char)
            escaped = True
            continue
        if char == '"':
            in_quotes = not in_quotes
            current.append(char)
            continue
        if char == "," and not in_quotes:
            pair = "".join(current).strip()
            current = []
            if "=" in pair:
                key, _, value = pair.partition("=")
                labels[key.strip()] = value.strip().strip('"')
            continue
        current.append(char)
    pair = "".join(current).strip()
    if "=" in pair:
        key, _, value = pair.partition("=")
        labels[key.strip()] = value.strip().strip('"')
    return labels


def parse_metrics(text: str) -> List[MetricSample]:
    """Parse Prometheus exposition text into samples.

    The exposition is parsed by scanning rather than by one big regex: the
    upstream's ``endpoint`` label contains a route template with braces
    (``{bank_id}``), which a ``[^}]*`` label pattern silently truncates —
    that used to drop every sample of the recall route.
    """
    samples: List[MetricSample] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name_match = _NAME.match(line)
        if not name_match:
            continue
        name = name_match.group("name")
        rest = line[name_match.end():].strip()
        labels: Dict[str, str] = {}
        if rest.startswith("{"):
            depth = 0
            in_quotes = False
            escaped = False
            end = -1
            for index, char in enumerate(rest):
                if escaped:
                    escaped = False
                    continue
                if char == "\\":
                    escaped = True
                    continue
                if char == '"':
                    in_quotes = not in_quotes
                    continue
                if in_quotes:
                    continue
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        end = index
                        break
            if end < 0:
                continue
            labels = _split_labels(rest[1:end])
            rest = rest[end + 1:].strip()
        if not rest:
            continue
        try:
            value = float(rest.split()[0])
        except ValueError:
            continue
        samples.append(MetricSample(name, labels, value))
    return samples


class MetricsAdapter:
    """Fetches and summarises the server's Prometheus metrics."""

    def __init__(self, base_url: str = "http://127.0.0.1:8888", timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def fetch_raw(self) -> str:
        request = urllib.request.Request(self.base_url + "/metrics")
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return response.read().decode("utf-8", "replace")

    def samples(self) -> List[MetricSample]:
        return parse_metrics(self.fetch_raw())

    def summary(self) -> Dict[str, Any]:
        """A compact, human-meaningful subset of the metric families."""
        try:
            samples = self.samples()
        except (urllib.error.URLError, OSError) as exc:
            return {"available": False, "error": str(exc)[:200], "metrics": {}}
        metrics: Dict[str, Any] = {}
        for sample in samples:
            base = re.sub(r"_(count|sum|total|bucket)$", "", sample.name)
            # The family name in the exposition keeps the suffix
            # (``..._tokens_total``), while the suffix-stripped base does not
            # (``..._tokens``). Look up both, otherwise counters silently
            # never reach the summary.
            label = INTERESTING.get(base) or INTERESTING.get(sample.name)
            if not label:
                continue
            entry = metrics.setdefault(label, {"metric": base, "samples": []})
            entry["samples"].append(sample.to_dict())
        for entry in metrics.values():
            entry["samples"] = entry["samples"][:20]
        return {
            "available": True,
            "total_samples": len(samples),
            "families": len({s.name for s in samples}),
            "metrics": metrics,
        }


# ── P2-8: hardware identification and baseline comparison ─────────────

@dataclass
class HardwareProfile:
    """Measured hardware of the host the toolkit runs on."""

    cpu_cores: Optional[int] = None
    memory_total_bytes: Optional[int] = None
    cpu_affinity: Optional[int] = None
    sources: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cpu_cores": self.cpu_cores,
            "cpu_affinity": self.cpu_affinity,
            "memory_total_bytes": self.memory_total_bytes,
            "memory_total_gib": (
                round(self.memory_total_bytes / (1024 ** 3), 2)
                if self.memory_total_bytes else None
            ),
            "sources": dict(self.sources),
        }


def detect_cpu_cores() -> Optional[int]:
    """Logical CPU count of the host (``None`` when it cannot be read)."""
    try:
        count = os.cpu_count()
    except OSError:  # pragma: no cover - os.cpu_count does not raise in CPython
        count = None
    if count:
        return int(count)
    return None


def detect_cpu_affinity() -> Optional[int]:
    """CPUs this process may actually run on (cgroup/cpuset aware)."""
    getter = getattr(os, "sched_getaffinity", None)
    if getter is None:
        return None
    try:
        return len(getter(0))
    except OSError:
        return None


def detect_memory_total_bytes() -> Optional[int]:
    """Total physical memory of the host, in bytes.

    ``/proc/meminfo`` first (Linux), then ``sysconf`` as a fallback. The
    value is the *host* total: a cgroup limit is a deployment concern and is
    reported separately by the compose resource limits.
    """
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                return int(parts[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    try:
        return int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, ValueError, OSError):
        return None


def hardware_profile() -> HardwareProfile:
    """Read the current host's hardware facts."""
    cores = detect_cpu_cores()
    memory = detect_memory_total_bytes()
    affinity = detect_cpu_affinity()
    sources = {
        "cpu_cores": "os.cpu_count()" if cores else "unavailable",
        "memory_total_bytes": "/proc/meminfo MemTotal" if memory else "unavailable",
    }
    if affinity is not None:
        sources["cpu_affinity"] = "os.sched_getaffinity(0)"
    return HardwareProfile(cpu_cores=cores, memory_total_bytes=memory,
                           cpu_affinity=affinity, sources=sources)


def _verdict(measured: Optional[float], baseline: float) -> str:
    if measured is None:
        return VERDICT_UNKNOWN
    if measured < baseline:
        return VERDICT_BELOW
    if measured == baseline:
        return VERDICT_AT
    return VERDICT_ABOVE


def _combine_verdicts(verdicts: List[str]) -> str:
    if not verdicts:
        return VERDICT_UNKNOWN
    if VERDICT_BELOW in verdicts:
        return VERDICT_BELOW
    if VERDICT_UNKNOWN in verdicts:
        return VERDICT_UNKNOWN
    if all(v == VERDICT_ABOVE for v in verdicts):
        return VERDICT_ABOVE
    return VERDICT_AT


def hardware_baseline(profile: Optional[HardwareProfile] = None,
                      cpu_cores: Optional[int] = None,
                      memory_total_bytes: Optional[int] = None) -> Dict[str, Any]:
    """Compare this host against the project's measured tuning baseline.

    ``cpu_cores`` / ``memory_total_bytes`` override the detected values;
    they exist so the report can be evaluated against a *known* machine
    (and so the behaviour is testable without touching the real host).

    The report states plainly whether the machine is **below / at / above**
    the baseline, because that is the whole point of the audit finding: the
    tuning numbers in the repository were measured on one 4 vCPU / 8 GiB
    host and are not automatically optimal elsewhere.
    """
    detected = profile or hardware_profile()
    cores = cpu_cores if cpu_cores is not None else detected.cpu_cores
    memory = memory_total_bytes if memory_total_bytes is not None else detected.memory_total_bytes
    # The overrides must also show up in the reported measurement, otherwise
    # the report would claim one machine and recommend for another.
    measured = detected.to_dict()
    measured["cpu_cores"] = cores
    measured["memory_total_bytes"] = memory
    measured["memory_total_gib"] = (
        round(memory / (1024 ** 3), 2) if memory else None
    )

    resources = [
        {
            "resource": "cpu_cores",
            "measured": cores,
            "baseline": BASELINE_CPU_CORES,
            "unit": "logical cores",
            "verdict": _verdict(cores, BASELINE_CPU_CORES),
            "detail": (
                f"调优基线为 {BASELINE_CPU_CORES} vCPU；"
                f"本机 {cores} vCPU。"
                if cores is not None else "无法读取 CPU 核数。"
            ),
        },
        {
            "resource": "memory_total",
            "measured": memory,
            "baseline": BASELINE_MEMORY_BYTES,
            "unit": "bytes",
            "verdict": _verdict(memory, BASELINE_MEMORY_BYTES),
            "detail": (
                f"调优基线为 {BASELINE_MEMORY_BYTES // (1024 ** 3)} GiB；"
                f"本机 {round(memory / (1024 ** 3), 2)} GiB。"
                if memory is not None else "无法读取内存总量。"
            ),
        },
    ]
    verdict = _combine_verdicts([r["verdict"] for r in resources])
    notes: List[str] = []
    if detected.cpu_affinity is not None and detected.cpu_cores is not None:
        if detected.cpu_affinity < detected.cpu_cores:
            notes.append(
                f"本进程仅可使用 {detected.cpu_affinity}/{detected.cpu_cores} 个 CPU"
                "（cpuset/亲和性限制），实际并行度低于标称核数。"
            )
    notes.append(BASELINE_SOURCE)
    return {
        "report_version": "1.0",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "verdict": verdict,
        "verdict_meaning": {
            VERDICT_BELOW: "低于调优基线：README 中的调优数值偏乐观，需下调或重新实测",
            VERDICT_AT: "达到调优基线：README 中的调优数值可直接使用",
            VERDICT_ABOVE: "高于调优基线：硬件有余量，可上调候选上限/并发，但收益需实测",
            VERDICT_UNKNOWN: "无法读取硬件信息，不能判定",
        },
        "baseline": {
            "cpu_cores": BASELINE_CPU_CORES,
            "memory_bytes": BASELINE_MEMORY_BYTES,
            "memory_gib": BASELINE_MEMORY_BYTES // (1024 ** 3),
            "source": BASELINE_SOURCE,
        },
        "measured": measured,
        "resources": resources,
        "notes": notes,
    }


# ── P2-8: configuration recommendation (advisory, never writes) ────────

def read_env_values(path: Path) -> Dict[str, str]:
    """Parse a ``.env``-style file into a dict (comments and blanks ignored).

    Read-only. The toolkit deliberately keeps this parser local to the ops
    layer so that recommending a configuration never drags the CLI core
    (and its process-wide side effects) into the ops package.
    """
    values: Dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def _round_to(value: float, step: int) -> int:
    return max(step, int(round(value / step)) * step)


def _round_pow2(value: float) -> int:
    result = 8
    while result * 2 <= value and result < 64:
        result *= 2
    return result


def recommend_configuration(profile: Optional[HardwareProfile] = None,
                            cpu_cores: Optional[int] = None,
                            memory_total_bytes: Optional[int] = None,
                            env_path: Optional[Path] = None) -> Dict[str, Any]:
    """Recommend tuning values for the measured hardware — **without writing**.

    The audit asked for "配置推荐与回滚". Applying a configuration change to
    a running deployment is outside the toolkit's authority, so this
    function only *reports*. It never writes ``.env`` (or anything else);
    ``env_path`` is read exclusively, to show the current value and the
    value that would have to be restored if an operator applied the
    recommendation by hand.

    Scaling model: the repository's measured optimum at 4 vCPU / 8 GiB is
    the anchor. The candidate ceiling scales with the *smaller* of the CPU
    and memory factors (the local cross-encoder reranker is bound by both),
    the batch size with CPU only (it is a CPU-bound kernel), and the LLM
    concurrency with CPU. Timeouts and ``reasoning_effort`` are model-bound,
    not host-bound, so they do not scale.
    """
    baseline = hardware_baseline(profile, cpu_cores=cpu_cores,
                                 memory_total_bytes=memory_total_bytes)
    measured = baseline["measured"]
    cores = measured["cpu_cores"]
    memory = measured["memory_total_bytes"]

    cpu_factor = (cores / BASELINE_CPU_CORES) if cores else None
    mem_factor = (memory / BASELINE_MEMORY_BYTES) if memory else None
    factors = [f for f in (cpu_factor, mem_factor) if f is not None]
    scale = min(factors) if factors else 1.0

    at_baseline = (cores == BASELINE_CPU_CORES
                   and memory == BASELINE_MEMORY_BYTES)
    confidence = "measured" if at_baseline else "extrapolated"

    candidates = min(300, max(50, _round_to(150 * scale, 25)))
    batch_size = min(64, max(8, _round_pow2(16 * (cpu_factor or 1.0))))
    llm_concurrent = int(max(2, min(32, 2 * (cores or BASELINE_CPU_CORES))))
    consolidation_concurrent = int(max(1, min(16, cores or BASELINE_CPU_CORES)))
    retain_concurrent = consolidation_concurrent
    reflect_concurrent = int(max(1, min(8, (cores or BASELINE_CPU_CORES) // 2)))
    cpu_limit = max(1, min(BASELINE_CPU_CORES, cores or BASELINE_CPU_CORES))
    memory_limit_gib = max(1, min(BASELINE_MEMORY_BYTES // (1024 ** 3),
                                  int(memory // (1024 ** 3)) if memory else
                                  BASELINE_MEMORY_BYTES // (1024 ** 3)))

    recommendations: List[Dict[str, Any]] = [
        {
            "env_var": "HINDSIGHT_API_RERANKER_MAX_CANDIDATES",
            "recommended": str(candidates),
            "baseline": "150",
            "upstream_default": "300",
            "rationale": ("本地 cross-encoder 在 CPU 上逐条打分，候选上限是延迟主因"
                          f"（基线实测 300→150 使 rerank 阶段 76.9s→9.2s）。"
                          f"按硬件比例 ×{scale:.2f} 缩放，下限 50、上限 300。"),
        },
        {
            "env_var": "HINDSIGHT_API_RERANKER_LOCAL_BATCH_SIZE",
            "recommended": str(batch_size),
            "baseline": "16",
            "upstream_default": "32",
            "rationale": ("批大小是 CPU 密集内核，按核数缩放（基线 4 vCPU 时为 16，"
                          "实测 -18% 延迟）。"),
        },
        {
            "env_var": "HINDSIGHT_API_RERANKER_MAX_TOKENS_PER_CANDIDATE",
            "recommended": "256",
            "baseline": "256",
            "upstream_default": "unlimited",
            "rationale": ("打分前截断超长候选，与硬件无关：保持 256 可同时省内存与时间，"
                          "继续下调会损失召回精度。"),
        },
        {
            "env_var": "HINDSIGHT_API_RERANKER_LOCAL_BUCKET_BATCHING",
            "recommended": "true",
            "baseline": "true",
            "upstream_default": "false",
            "rationale": "按长度分桶减少 padding 浪费（基线实测 -34%），与硬件无关。",
        },
        {
            "env_var": "HINDSIGHT_API_LLM_REASONING_EFFORT",
            "recommended": "none",
            "baseline": "none",
            "upstream_default": "unset",
            "rationale": ("模型行为而非硬件行为：默认开启扩展思考的模型会把超时预算耗在推理"
                          "token 上（基线实测 consolidation 58.6s 失败 → 6.4s）。"
                          "注意 MiniMax-CN 拒绝 none，必须按成员覆盖为 low。"),
        },
        {
            "env_var": "HINDSIGHT_API_LLM_MAX_CONCURRENT",
            "recommended": str(llm_concurrent),
            "baseline": "8",
            "upstream_default": "32",
            "rationale": "全局并发按核数的 2 倍（基线 4 vCPU → 8）；上游默认 32 对 4 vCPU 偏大。",
        },
        {
            "env_var": "HINDSIGHT_API_CONSOLIDATION_LLM_MAX_CONCURRENT",
            "recommended": str(consolidation_concurrent),
            "baseline": "4",
            "upstream_default": "32",
            "rationale": "consolidation 单批负载最重，按核数 1 倍（基线 4 vCPU → 4）。",
        },
        {
            "env_var": "HINDSIGHT_API_RETAIN_LLM_MAX_CONCURRENT",
            "recommended": str(retain_concurrent),
            "baseline": "4",
            "upstream_default": "32",
            "rationale": "retain 与 consolidation 同量级，按核数 1 倍。",
        },
        {
            "env_var": "HINDSIGHT_API_REFLECT_LLM_MAX_CONCURRENT",
            "recommended": str(reflect_concurrent),
            "baseline": "2",
            "upstream_default": "32",
            "rationale": "reflect 最轻量，按核数的一半（基线 4 vCPU → 2）。",
        },
        {
            "env_var": "HINDSIGHT_API_LLM_TIMEOUT",
            "recommended": "300",
            "baseline": "300",
            "upstream_default": "900",
            "rationale": ("超时由模型延迟而非主机算力决定，不随硬件缩放；"
                          "基线按 p99×3 定档（consolidation 180 / retain 120 / reflect 60）。"),
        },
        {
            "env_var": "HINDSIGHT_CPUS_LIMIT",
            "recommended": str(cpu_limit),
            "baseline": "4",
            "upstream_default": "unset",
            "rationale": "容器 CPU 上限不得超过本机核数；基线部署固定 4。",
        },
        {
            "env_var": "HINDSIGHT_MEMORY_LIMIT",
            "recommended": f"{memory_limit_gib}G",
            "baseline": "8G",
            "upstream_default": "unset",
            "rationale": "容器内存上限不得超过本机可用内存；基线部署固定 8G。",
        },
    ]

    current: Dict[str, str] = {}
    if env_path is not None:
        current = read_env_values(Path(env_path))
    for item in recommendations:
        value = current.get(item["env_var"])
        item["current"] = value
        item["changed"] = value is not None and value != item["recommended"]
        item["confidence"] = confidence

    caveats = [
        "本报告只输出建议，不会写入 .env 或任何配置文件。",
        ("recommendations.confidence = measured 表示该组数值来自 2026-11-30 的 4 vCPU / 8 GiB 实测；"
         if at_baseline else
         "recommendations.confidence = extrapolated 表示本机硬件不同于实测基线，"
         "数值由缩放模型推导，未经本机实测——审计要求的『跨硬件实测基线』仍需在本机跑 benchmark 确认；"),
        "候选上限调小会牺牲召回精度；召回质量与延迟需一起衡量（本仓库的召回质量评估见 toolkit/scripts/memory_quality_eval.py）。",
    ]

    return {
        "report_version": RECOMMENDATION_VERSION,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "applies": False,
        "writes_files": False,
        "note": "仅输出建议，不自动修改 .env（修改线上配置超出本工具的授权范围）。",
        "hardware_verdict": baseline["verdict"],
        "hardware": baseline,
        "scale_factor": round(scale, 3),
        "recommendations": recommendations,
        "rollback": {
            "required": False,
            "reason": "本工具不写入配置，因此不产生需要回滚的改动。",
            "previous_values": {item["env_var"]: item["current"]
                                for item in recommendations},
            "procedure": (
                "若运维已手工应用建议：先备份 .env（cp .env .env.bak.manual-<ts>），"
                "再按 previous_values 还原对应变量（值为 null 表示该变量此前未设置，"
                "删除该行即可）。"
            ),
        },
        "caveats": caveats,
    }


# ── P2-8: recall latency and token consumption ────────────────────────

def _histogram_quantile(buckets: List[Tuple[float, float]], count: float,
                        quantile: float) -> Optional[float]:
    """Prometheus-style quantile over cumulative ``(le, cumulative)`` buckets."""
    if count <= 0 or not buckets:
        return None
    target = quantile * count
    previous_bound = 0.0
    previous_count = 0.0
    for bound, cumulative in buckets:
        if bound == float("inf"):
            # Everything beyond the last finite bound: report that bound.
            return previous_bound if previous_bound > 0 else None
        if cumulative >= target:
            if cumulative == previous_count:
                return bound
            span = bound - previous_bound
            if span <= 0:
                return bound
            fraction = (target - previous_count) / (cumulative - previous_count)
            return previous_bound + span * fraction
        previous_bound = bound
        previous_count = cumulative
    return None


def _endpoint_matches(labels: Dict[str, str], needle: str) -> bool:
    endpoint = labels.get("endpoint", "")
    return needle in endpoint


def recall_latency(samples: List[MetricSample]) -> Dict[str, Any]:
    """End-to-end recall request latency, read from the upstream histogram.

    The upstream exposes ``hindsight_http_duration_seconds`` labelled with
    the request route; the recall route is
    ``/v1/{tenant}/banks/{bank_id}/memories/recall``. Percentiles come from
    the histogram buckets, the mean from ``_sum``/``_count``.

    Per-phase durations (``hindsight_recall_phase_duration_seconds``) are
    reported separately by :func:`recall_phase_latency`: the upstream
    documents them as *subsets*, not siblings, so they must not be summed.
    """
    buckets: Dict[str, List[Tuple[float, float]]] = {}
    counts: Dict[str, float] = {}
    sums: Dict[str, float] = {}
    for sample in samples:
        if not _endpoint_matches(sample.labels, "/memories/recall"):
            continue
        if sample.name == "hindsight_http_duration_seconds_bucket":
            try:
                upper = float(sample.labels.get("le", "+Inf"))
            except ValueError:
                upper = float("inf")
            buckets.setdefault("recall", []).append((upper, sample.value))
        elif sample.name == "hindsight_http_duration_seconds_count":
            counts["recall"] = counts.get("recall", 0.0) + sample.value
        elif sample.name == "hindsight_http_duration_seconds_sum":
            sums["recall"] = sums.get("recall", 0.0) + sample.value

    if not buckets:
        return {
            "available": False,
            "reason": "上游 /metrics 未暴露 recall 路由的 http_duration 直方图，无法采集",
            "source": "hindsight_http_duration_seconds{endpoint=.../memories/recall}",
        }

    ordered = sorted(buckets.get("recall", []), key=lambda item: item[0])
    count = counts.get("recall", 0.0)
    total = sums.get("recall", 0.0)
    quantiles = {
        "p50": _histogram_quantile(ordered, count, 0.50),
        "p90": _histogram_quantile(ordered, count, 0.90),
        "p99": _histogram_quantile(ordered, count, 0.99),
    }
    return {
        "available": True,
        "source": "hindsight_http_duration_seconds{endpoint=.../memories/recall}",
        "requests": count,
        "mean_seconds": round(total / count, 4) if count else None,
        "quantiles_seconds": {k: (round(v, 4) if v is not None else None)
                              for k, v in quantiles.items()},
        "reference": {
            "p50_seconds": REFERENCE_RECALL_P50_SECONDS,
            "source": REFERENCE_RECALL_SOURCE,
            "meets_reference": (
                quantiles["p50"] is not None
                and quantiles["p50"] <= REFERENCE_RECALL_P50_SECONDS
            ),
        },
    }


def recall_phase_latency(samples: List[MetricSample]) -> Dict[str, Any]:
    """Per-phase recall durations.

    The upstream's own HELP text states these phases are *subsets, not
    siblings*, so the phases are reported one by one and are never summed
    into a "total recall time".
    """
    counts: Dict[str, float] = {}
    sums: Dict[str, float] = {}
    for sample in samples:
        if not sample.name.startswith("hindsight_recall_phase_duration_seconds"):
            continue
        phase = sample.labels.get("phase", "unknown")
        if sample.name.endswith("_count"):
            counts[phase] = counts.get(phase, 0.0) + sample.value
        elif sample.name.endswith("_sum"):
            sums[phase] = sums.get(phase, 0.0) + sample.value
    if not counts:
        return {
            "available": False,
            "reason": "上游 /metrics 未暴露 recall 阶段耗时直方图，无法采集",
            "source": "hindsight_recall_phase_duration_seconds",
        }
    phases = {
        phase: {
            "observations": counts[phase],
            "total_seconds": round(sums.get(phase, 0.0), 4),
            "mean_seconds": (round(sums.get(phase, 0.0) / counts[phase], 4)
                              if counts[phase] else None),
        }
        for phase in sorted(counts)
    }
    return {
        "available": True,
        "source": "hindsight_recall_phase_duration_seconds",
        "caveat": "上游声明各阶段是子集而非并列，阶段耗时不可相加为 recall 总耗时",
        "phases": phases,
    }


def token_usage(samples: List[MetricSample]) -> Dict[str, Any]:
    """LLM token consumption, read from the upstream counters.

    The upstream exposes ``hindsight_llm_tokens_{input,output,
    cached_input}_tokens_total``. These are **cumulative counters** since
    server start; a delta needs two scrapes. The numbers are broken down by
    ``scope`` so that consolidation / retain / verification can be compared.
    """
    families = {
        "input_tokens": "hindsight_llm_tokens_input_tokens_total",
        "output_tokens": "hindsight_llm_tokens_output_tokens_total",
        "cached_input_tokens": "hindsight_llm_tokens_cached_input_tokens_total",
    }
    totals: Dict[str, float] = {}
    by_scope: Dict[str, Dict[str, float]] = {}
    models: Dict[str, float] = {}
    for kind, metric in families.items():
        for sample in samples:
            if sample.name != metric:
                continue
            totals[kind] = totals.get(kind, 0.0) + sample.value
            scope = sample.labels.get("scope", "unknown")
            by_scope.setdefault(scope, {})
            by_scope[scope][kind] = by_scope[scope].get(kind, 0.0) + sample.value
            model = sample.labels.get("model", "unknown")
            models[model] = models.get(model, 0.0) + sample.value
    if not totals:
        return {
            "available": False,
            "reason": "上游 /metrics 未暴露 token 计数器，无法采集",
            "source": ", ".join(families.values()),
        }
    return {
        "available": True,
        "source": ", ".join(families.values()),
        "counter_semantics": "累计计数器（自服务启动起），差值需要两次抓取",
        "totals": {k: int(v) for k, v in totals.items()},
        "by_scope": {
            scope: {k: int(v) for k, v in values.items()}
            for scope, values in sorted(by_scope.items())
        },
        "by_model": {model: int(value) for model, value in sorted(models.items())},
    }


def combine_quality_and_latency(quality: Optional[Dict[str, Any]] = None,
                                 latency: Optional[Dict[str, Any]] = None,
                                 token: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Judge recall quality *and* recall latency together.

    Audit P2-8 asks for the two to be weighed together, because the
    obvious way to make recall fast is to cut the candidate ceiling — which
    silently trades recall quality away. A latency-only report would show
    the "improvement" and hide the cost.

    ``quality`` is the summary produced by
    ``toolkit/scripts/memory_quality_eval.py`` (it carries ``recall_rate``
    and ``avg_recall_seconds``); ``latency`` and ``token`` are the
    sections produced by :func:`recall_latency` and :func:`token_usage`.

    The verdict is deliberately conservative: without a quality measurement
    there is no evidence that the speed came for free, so the verdict is
    ``unknown``, not ``good``.
    """
    quality = quality or {}
    latency = latency or {}
    token = token or {}

    recall_rate = quality.get("recall_rate")
    latency_p50 = (latency.get("quantiles_seconds") or {}).get("p50")
    quality_seconds = quality.get("avg_recall_seconds")

    notes: List[str] = []
    if recall_rate is None:
        notes.append("没有召回质量测量，无法确认延迟收益没有牺牲召回精度")
    elif recall_rate < 1.0:
        notes.append(f"召回率 {recall_rate} < 1.0：降低候选上限已经损失了召回质量，"
                     "延迟收益不能单独采信")
    if quality_seconds is not None and latency_p50 is not None:
        notes.append(f"质量评估的 recall 平均耗时 {quality_seconds}s 与 "
                     f"Prometheus p50 {latency_p50}s 来自不同负载，仅供对照")

    if recall_rate is None:
        verdict = "unknown"
    elif recall_rate >= 1.0 and (latency_p50 is None or
                                  latency_p50 <= REFERENCE_RECALL_P50_SECONDS):
        verdict = "good"
    elif recall_rate >= 1.0:
        verdict = "quality_ok_latency_high"
    else:
        verdict = "quality_degraded"

    token_totals = token.get("totals") or {}
    return {
        "available": bool(quality) or bool(latency),
        "verdict": verdict,
        "verdict_meaning": {
            "good": "召回质量无损且延迟达到参考值",
            "quality_ok_latency_high": "召回质量无损，但延迟高于参考值",
            "quality_degraded": "召回质量已下降（候选上限可能过小）",
            "unknown": "缺少召回质量测量，无法综合判定",
        },
        "quality": {
            "recall_rate": recall_rate,
            "avg_recall_seconds": quality_seconds,
            "source": "toolkit/scripts/memory_quality_eval.py",
        },
        "latency": {
            "p50_seconds": latency_p50,
            "reference_p50_seconds": REFERENCE_RECALL_P50_SECONDS,
            "meets_reference": (latency.get("reference") or {}).get("meets_reference"),
        },
        "tokens": {
            "input": token_totals.get("input_tokens"),
            "output": token_totals.get("output_tokens"),
            "cached": token_totals.get("cached_input_tokens"),
        },
        "notes": notes,
    }


def performance_report(base_url: str = "http://127.0.0.1:8888",
                       profile: Optional[HardwareProfile] = None,
                       timeout: float = 15.0,
                       quality: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Hardware baseline + measured recall latency + token consumption."""
    report: Dict[str, Any] = {
        "report_version": "1.0",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hardware": hardware_baseline(profile),
    }
    try:
        samples = MetricsAdapter(base_url, timeout=timeout).samples()
    except (urllib.error.URLError, OSError) as exc:
        report["error"] = str(exc)[:200]
        report["recall_latency"] = {
            "available": False,
            "reason": f"无法抓取 /metrics：{str(exc)[:120]}",
        }
        report["token_usage"] = {
            "available": False,
            "reason": f"无法抓取 /metrics：{str(exc)[:120]}",
        }
        report["quality_and_latency"] = combine_quality_and_latency(quality)
        return report
    report["recall_latency"] = recall_latency(samples)
    report["recall_phase_latency"] = recall_phase_latency(samples)
    report["token_usage"] = token_usage(samples)
    report["quality_and_latency"] = combine_quality_and_latency(
        quality, report["recall_latency"], report["token_usage"])
    return report


__all__ = [
    "MetricsAdapter",
    "MetricSample",
    "parse_metrics",
    "INTERESTING",
    "HardwareProfile",
    "hardware_profile",
    "hardware_baseline",
    "recommend_configuration",
    "read_env_values",
    "recall_latency",
    "recall_phase_latency",
    "token_usage",
    "combine_quality_and_latency",
    "performance_report",
    "BASELINE_CPU_CORES",
    "BASELINE_MEMORY_BYTES",
    "REFERENCE_RECALL_P50_SECONDS",
]
