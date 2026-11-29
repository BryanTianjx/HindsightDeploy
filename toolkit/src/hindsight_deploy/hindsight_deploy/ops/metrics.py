"""Metrics Adapter: read the server's Prometheus endpoint.

The audit listed a Metrics Adapter under Observability. Hindsight already
exposes a Prometheus endpoint (``/metrics``), so this adapter does not
re-invent metrics — it surfaces the ones that matter for operating the
deployment and provides a readiness summary that other tooling can consume.
"""
from __future__ import annotations

import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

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

_LINE = re.compile(r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)\{(?P<labels>[^}]*)\}\s+(?P<value>\S+)\s*$")
_PLAIN = re.compile(r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)\s+(?P<value>\S+)\s*$")


@dataclass
class MetricSample:
    name: str
    labels: Dict[str, str] = field(default_factory=dict)
    value: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "labels": self.labels, "value": self.value}


def parse_metrics(text: str) -> List[MetricSample]:
    """Parse Prometheus exposition text into samples."""
    samples: List[MetricSample] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _LINE.match(line)
        if match:
            labels: Dict[str, str] = {}
            for pair in match.group("labels").split(","):
                if "=" in pair:
                    key, _, value = pair.partition("=")
                    labels[key.strip()] = value.strip().strip('"')
            try:
                value = float(match.group("value"))
            except ValueError:
                continue
            samples.append(MetricSample(match.group("name"), labels, value))
            continue
        match = _PLAIN.match(line)
        if match:
            try:
                value = float(match.group("value"))
            except ValueError:
                continue
            samples.append(MetricSample(match.group("name"), {}, value))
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
            label = INTERESTING.get(base)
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


__all__ = ["MetricsAdapter", "MetricSample", "parse_metrics", "INTERESTING"]
