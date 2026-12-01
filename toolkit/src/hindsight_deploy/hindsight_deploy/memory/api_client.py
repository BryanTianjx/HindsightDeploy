"""Small HTTP client for Hindsight External REST endpoints."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

DEFAULT_API_URL = "http://localhost:8888"
DEFAULT_TENANT = "default"


class HindsightAPIError(RuntimeError):
    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class InsecureTransportError(HindsightAPIError):
    """Raised when a remote (non-loopback) URL is used without TLS."""


class AuthAdapter:
    """Extension point for authentication schemes (SEC-06).

    The default implementation sends no credentials, matching a local
    single-host deployment. A deployment that puts Hindsight behind a proxy
    or a remote endpoint can subclass this and inject the right header
    (e.g. ``Authorization: Bearer <token>``) without touching the client.
    """

    def headers(self) -> Dict[str, str]:
        return {}


class BearerTokenAuth(AuthAdapter):
    """Simple bearer-token adapter."""

    def __init__(self, token: str) -> None:
        self._token = token

    def headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}


class ApiKeyAuth(AuthAdapter):
    """Simple ``X-API-Key`` adapter."""

    def __init__(self, key: str, header: str = "X-API-Key") -> None:
        self._key = key
        self._header = header

    def headers(self) -> Dict[str, str]:
        return {self._header: self._key}


def _is_loopback(host: str) -> bool:
    host = host.lower()
    return host in {"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"} or host.startswith("127.")


def validate_base_url(url: str, allow_insecure: bool = False) -> None:
    """Fail closed for remote plain-HTTP endpoints (SEC-05).

    A loopback endpoint is trusted (it never leaves the host). Any other
    host must use HTTPS, because the traffic would otherwise carry API keys
    and memory content in clear text.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise HindsightAPIError(f"unsupported API URL scheme: {parsed.scheme!r}")
    host = parsed.hostname or ""
    if parsed.scheme == "http" and not _is_loopback(host) and not allow_insecure:
        raise InsecureTransportError(
            f"refusing plain HTTP for non-loopback API URL {url!r}; "
            "use https:// or explicitly opt in via allow_insecure."
        )


class HindsightClient:
    def __init__(self, base_url: str = DEFAULT_API_URL, tenant: str = DEFAULT_TENANT,
                 timeout: float = 60.0, auth: Optional[AuthAdapter] = None,
                 allow_insecure: bool = False) -> None:
        self.base_url = base_url.rstrip("/")
        self.tenant = tenant
        self.timeout = timeout
        self.auth = auth or AuthAdapter()
        validate_base_url(self.base_url, allow_insecure=allow_insecure)

    def _bank_path(self, bank_id: str, suffix: str = "") -> str:
        bank = urllib.parse.quote(bank_id, safe="")
        tenant = urllib.parse.quote(self.tenant, safe="")
        return f"/v1/{tenant}/banks/{bank}{suffix}"

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None,
                 timeout: Optional[float] = None) -> Any:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        for key, value in self.auth.headers().items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                body = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise HindsightAPIError(
                f"{method} {path} -> HTTP {exc.code}: {detail}", status_code=exc.code
            ) from exc
        except urllib.error.URLError as exc:
            raise HindsightAPIError(f"{method} {path} -> connection failed: {exc.reason}") from exc
        if not body.strip():
            return None
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return body

    def version(self) -> Dict[str, Any]:
        """Server version and feature flags."""
        doc = self._request("GET", "/version", timeout=15)
        return doc if isinstance(doc, dict) else {}

    def health(self) -> Dict[str, Any]:
        return self._request("GET", "/health", timeout=15)

    def is_healthy(self) -> bool:
        try:
            doc = self.health()
        except HindsightAPIError:
            return False
        return bool(isinstance(doc, dict) and doc.get("status") == "healthy")

    def list_banks(self) -> List[Dict[str, Any]]:
        doc = self._request("GET", f"/v1/{urllib.parse.quote(self.tenant, safe='')}/banks")
        return list(doc.get("banks", [])) if isinstance(doc, dict) else []

    def bank_ids(self) -> List[str]:
        return [b["bank_id"] for b in self.list_banks() if isinstance(b, dict) and b.get("bank_id")]

    def get_bank(self, bank_id: str) -> Dict[str, Any]:
        return self._request("GET", self._bank_path(bank_id))

    def bank_exists(self, bank_id: str) -> bool:
        try:
            self.get_bank(bank_id)
            return True
        except HindsightAPIError as exc:
            if exc.status_code == 404:
                return False
            raise

    def create_bank(self, bank_id: str, mission: str = "",
                    disposition: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"bank_id": bank_id}
        if mission:
            payload["mission"] = mission
        if disposition:
            payload["disposition"] = disposition
        return self._request("PUT", self._bank_path(bank_id), payload)

    def update_bank(self, bank_id: str, mission: str = "") -> Dict[str, Any]:
        payload = {"mission": mission} if mission else {}
        return self._request("PATCH", self._bank_path(bank_id), payload)

    def count_memories(self, bank_id: str) -> int:
        doc = self._request("GET", self._bank_path(
            bank_id, "/memories/list?limit=1&offset=0"
        ))
        return int(doc.get("total", 0)) if isinstance(doc, dict) else 0

    def list_memories(self, bank_id: str, limit: int = 100, offset: int = 0) -> Dict[str, Any]:
        return self._request("GET", self._bank_path(
            bank_id, f"/memories/list?limit={limit}&offset={offset}"
        ))

    def retain(self, bank_id: str, content: str, context: str = "general",
               tags: Optional[List[str]] = None, async_: bool = False,
               timeout: float = 900.0) -> Dict[str, Any]:
        item: Dict[str, Any] = {"content": content, "context": context}
        if tags:
            item["tags"] = tags
        payload: Dict[str, Any] = {"items": [item]}
        if async_:
            payload["async"] = True
        return self._request("POST", self._bank_path(bank_id, "/memories"),
                              payload, timeout=timeout)

    def recall(self, bank_id: str, query: str, budget: str = "mid") -> Dict[str, Any]:
        return self._request("POST", self._bank_path(bank_id, "/memories/recall"),
                             {"query": query, "budget": budget}, timeout=180)

    def recall_timed(self, bank_id: str, query: str, budget: str = "mid") -> Dict[str, Any]:
        """Recall plus the client-side wall-clock latency of the call.

        The upstream ``/memories/recall`` response does not carry a duration
        (its ``trace`` is null unless the server is started with tracing on),
        so the latency is measured here and returned under ``client_latency``
        next to the raw response. The server-side view is the Prometheus
        histogram, read via :func:`hindsight_deploy.ops.metrics.recall_latency`.
        """
        started = time.monotonic()
        response = self.recall(bank_id, query, budget=budget)
        elapsed = time.monotonic() - started
        result: Dict[str, Any] = dict(response) if isinstance(response, dict) else {"response": response}
        result["client_latency"] = {
            "seconds": round(elapsed, 4),
            "budget": budget,
            "source": "client-side wall clock around POST /memories/recall",
        }
        return result

    # ── P2-8: token consumption and LLM call latency ─────────────────────
    def llm_requests(self, bank_id: str, limit: int = 50, offset: int = 0,
                     operation: Optional[str] = None, scope: Optional[str] = None,
                     status: Optional[str] = None) -> Dict[str, Any]:
        """Raw LLM request records (token counts, durations) for one bank.

        The upstream exposes this via the ``llm_trace`` feature
        (``/v1/{tenant}/banks/{bank_id}/llm-requests``). Each entry carries
        ``duration_ms``, ``input_tokens``, ``output_tokens``,
        ``cached_tokens``, ``thoughts_tokens`` and ``total_tokens``.

        If the upstream has tracing disabled the endpoint answers 404 and
        :class:`HindsightAPIError` is raised — callers should treat that as
        "not exposed", not as a failure.
        """
        query = f"limit={limit}&offset={offset}"
        for key, value in (("operation", operation), ("scope", scope), ("status", status)):
            if value:
                query += f"&{key}={urllib.parse.quote(str(value))}"
        return self._request("GET", self._bank_path(bank_id, f"/llm-requests?{query}"))

    def llm_request_stats(self, bank_id: str, period: str = "7d",
                          split_by: Optional[str] = None) -> Dict[str, Any]:
        """Aggregated LLM token totals for one bank over a time period."""
        query = f"period={urllib.parse.quote(period)}"
        if split_by:
            query += f"&split_by={urllib.parse.quote(split_by)}"
        return self._request("GET", self._bank_path(bank_id, f"/llm-requests/stats?{query}"))

    def token_usage(self, bank_id: str, period: str = "7d") -> Dict[str, Any]:
        """Token consumption for one bank, aggregated over ``period``.

        Returns a dict with the total input/output/cached/thoughts tokens
        and the number of buckets. When the upstream does not expose the
        trace, the method reports ``available: False`` with the reason
        instead of inventing numbers.
        """
        try:
            stats = self.llm_request_stats(bank_id, period=period)
        except HindsightAPIError as exc:
            if exc.status_code == 404:
                return {
                    "available": False,
                    "reason": "上游未暴露 llm-requests 端点（llm_trace 特性未启用），无法采集 token 用量",
                    "source": "GET /v1/{tenant}/banks/{bank_id}/llm-requests/stats",
                }
            raise
        totals = {"input": 0, "output": 0, "cached": 0, "thoughts": 0, "total": 0}
        buckets = stats.get("buckets") if isinstance(stats, dict) else None
        for bucket in buckets or []:
            tokens = bucket.get("tokens") or {}
            for key in totals:
                value = tokens.get(key)
                if isinstance(value, (int, float)):
                    totals[key] += int(value)
        return {
            "available": bool(buckets),
            "reason": "" if buckets else "上游返回的 stats 中没有 token 桶，无法采集",
            "source": "GET /v1/{tenant}/banks/{bank_id}/llm-requests/stats",
            "period": period,
            "totals": totals,
            "buckets": len(buckets or []),
        }

    def recall_latency(self, bank_id: str, limit: int = 50) -> Dict[str, Any]:
        """LLM-side latency of the recall operations of one bank.

        The recall request itself is timed by :meth:`recall_timed`; this
        method reports the *upstream* view: the duration of the LLM calls
        that the server made while serving recalls, taken from the trace
        records. Reranking latency is CPU-side and shows up in the
        Prometheus ``hindsight_recall_phase_duration_seconds`` histogram
        rather than here.
        """
        try:
            entries = self.llm_requests(bank_id, limit=limit, operation="recall")
        except HindsightAPIError as exc:
            if exc.status_code == 404:
                return {
                    "available": False,
                    "reason": "上游未暴露 llm-requests 端点（llm_trace 特性未启用），无法采集 recall 延迟",
                    "source": "GET /v1/{tenant}/banks/{bank_id}/llm-requests",
                }
            raise
        items = entries.get("items") if isinstance(entries, dict) else None
        durations = [i.get("duration_ms") for i in (items or [])
                     if isinstance(i.get("duration_ms"), (int, float))]
        if not durations:
            return {
                "available": False,
                "reason": "上游 trace 中没有 recall 记录的耗时字段，无法采集 recall 延迟",
                "source": "GET /v1/{tenant}/banks/{bank_id}/llm-requests",
                "records": len(items or []),
            }
        ordered = sorted(durations)
        return {
            "available": True,
            "source": "GET /v1/{tenant}/banks/{bank_id}/llm-requests?operation=recall",
            "records": len(durations),
            "mean_ms": round(sum(durations) / len(durations), 2),
            "p50_ms": ordered[len(ordered) // 2],
            "max_ms": ordered[-1],
        }

    def operation(self, bank_id: str, operation_id: str) -> Dict[str, Any]:
        operation = urllib.parse.quote(operation_id, safe="")
        return self._request("GET", self._bank_path(bank_id, f"/operations/{operation}"))

    def wait_operation(self, bank_id: str, operation_id: str, poll_seconds: float = 15,
                       max_seconds: float = 1800) -> Dict[str, Any]:
        deadline = time.monotonic() + max_seconds
        last: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self.operation(bank_id, operation_id)
            status = str(last.get("status", "")).lower()
            if status in {"completed", "failed", "error", "cancelled"}:
                return last
            time.sleep(poll_seconds)
        return {**last, "status": "timeout"}


__all__ = [
    "HindsightClient",
    "HindsightAPIError",
    "InsecureTransportError",
    "AuthAdapter",
    "BearerTokenAuth",
    "ApiKeyAuth",
    "validate_base_url",
    "DEFAULT_API_URL",
]
