"""
title: Chat Metrics
description: Records chat counts, tool calls by model, tool and status, provider token usage and timings when Open WebUI's OpenTelemetry metrics are enabled. Set models and tools to restrict exported names.
version: 1.3.0
required_open_webui_version: 0.14.3
"""

import re
import sys
from collections import Counter
from dataclasses import dataclass
from math import isfinite
from threading import Lock
from time import monotonic, time
from types import ModuleType

from pydantic import BaseModel, Field, model_validator


# Open WebUI loads each copy under a unique module name. Keep label budgets
# for the lifetime of the process, just like the SDK's cumulative series.
_registry_name = "_open_webui_plugin_chat_metrics"
_registry = sys.modules.setdefault(_registry_name, ModuleType(_registry_name))


def _metrics_enabled() -> bool:
    try:
        from open_webui.env import ENABLE_OTEL, ENABLE_OTEL_METRICS
    except ImportError:
        return False
    return ENABLE_OTEL and ENABLE_OTEL_METRICS


class _LabelBudget:
    def __init__(self, key: str, limit: int, pattern: str):
        self.labels, self.lock = vars(_registry).setdefault(key, (set(), Lock()))
        self.limit = limit
        self.pattern = re.compile(pattern)

    def valid(self, name) -> bool:
        return type(name) is str and len(name) <= 64 and name != "other" and self.pattern.fullmatch(name) is not None

    def reserve(self, names: tuple[str, ...]) -> None:
        if len(self.labels) >= self.limit or not self.lock.acquire(blocking=False):
            return
        try:
            for name in names:
                if len(self.labels) >= self.limit:
                    break
                self.labels.add(name)
        finally:
            self.lock.release()

    def configure(self, value: str) -> tuple[str, ...] | None:
        if not value.strip() or not _metrics_enabled():
            return None
        # An invalid nonblank list must stay restrictive, even if nothing qualifies.
        allowed = tuple(
            name for entry in value.split(",", self.limit)[:self.limit] if self.valid(name := entry.strip())
        )
        self.reserve(allowed)
        return allowed

    def label(self, name, allowed: tuple[str, ...] | None) -> str:
        if not self.valid(name) or (allowed is not None and name not in allowed):
            return "other"
        if name not in self.labels:
            # Retry the full list in order if the lock was busy during configuration.
            self.reserve(allowed if allowed is not None else (name,))
        return name if name in self.labels else "other"


_models = _LabelBudget("budget", 16, r"(?:[A-Za-z0-9][A-Za-z0-9_.-]*/)*[A-Za-z0-9][A-Za-z0-9_.:-]*")
_tools = _LabelBudget("tool_budget", 512, r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?")


def _tool_name(name, metadata: dict) -> str | None:
    # Only export names from the host registry, never arbitrary model output.
    tools = metadata.get("tools")
    if type(name) is not str or len(name) > 64 or not isinstance(tools, dict):
        return None
    tool = tools.get(name)
    if not isinstance(tool, dict):
        return None
    if tool.get("type") != "mcp":
        return name

    # Both halves can contain underscores. Match the client before replacing
    # the separator in Open WebUI's sanitized server_tool name.
    clients = metadata.get("mcp_clients")
    client = tool.get("client")
    if client is not None and isinstance(clients, dict):
        for server, connection in clients.items():
            if connection is client and isinstance(server, str):
                prefix = re.sub(r"[^a-zA-Z0-9_-]", "_", server)
                if name.startswith(prefix + "_"):
                    return prefix + "." + name[len(prefix) + 1:]
                # Open WebUI shortens long aliases to 55 characters plus _hash.
                if len(prefix) > 55 and name.startswith(prefix[:55]) and re.fullmatch(r"_[0-9a-f]{8}", name[55:]):
                    return name[:55] + "." + name[56:]
    return name


def _tool_counts(output, metadata: dict, allowed: tuple[str, ...] | None, since: float | None) -> Counter[tuple[str, str]]:
    counts = Counter()
    if not isinstance(output, list):
        return counts
    results = {
        item["call_id"]: item.get("status")
        for item in output
        if isinstance(item, dict)
        and item.get("type") == "function_call_output"
        and item.get("status") != "rejected"
        and isinstance(item.get("call_id"), str)
        and item["call_id"]
    }
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "function_call" or item.get("hidden"):
            continue
        if since is not None:
            started = item.get("started_at")
            if type(started) not in (int, float) or not since <= started < 2**63:
                continue
        call_id = item.get("call_id")
        if isinstance(call_id, str) and call_id in results:
            status = results.pop(call_id)
            if status not in ("completed", "failed"):
                status = "unknown"
            name = _tool_name(item.get("name"), metadata)
            counts[_tools.label(name, allowed), status] += 1
    return counts


@dataclass(slots=True)
class _Run:
    start: float
    attributes: dict
    tools_since: float | None = None
    first_content: bool = False
    calls: int = 0


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _speed(usage, outputs):
    for count_key, duration_key, scale in (
        ("eval_count", "eval_duration", 1_000_000_000),
        ("predicted_n", "predicted_ms", 1_000),
    ):
        duration = usage.get(duration_key)
        if _count(usage.get(count_key)) != outputs:
            continue
        if type(duration) in (int, float) and 0 < duration < 2**63:
            rate = outputs * scale / duration
            if isfinite(rate):
                return rate


class _Metrics:
    def __init__(self):
        from opentelemetry import metrics, trace
        from opentelemetry.context import Context

        # An empty Context is falsy and the SDK would use the active request span.
        self.context = trace.set_span_in_context(trace.INVALID_SPAN, Context())
        meter = metrics.get_meter("open_webui.chat_metrics")
        self.requests = meter.create_counter("webui.plugin.chat_metrics.requests", unit="1")
        self.completions = meter.create_counter("webui.plugin.chat_metrics.completions", unit="1")
        self.tool_calls = meter.create_counter("webui.plugin.chat_metrics.tool_calls", unit="1")
        self.missing = meter.create_counter("webui.plugin.chat_metrics.missing_usage", unit="1")
        self.inputs = meter.create_counter("webui.plugin.chat_metrics.input_tokens", unit="{token}")
        self.outputs = meter.create_counter("webui.plugin.chat_metrics.output_tokens", unit="{token}")
        seconds = (0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120, 300)
        self.elapsed = meter.create_histogram(
            "webui.plugin.chat_metrics.duration", unit="s", explicit_bucket_boundaries_advisory=seconds
        )
        self.first = meter.create_histogram(
            "webui.plugin.chat_metrics.time_to_first_content", unit="s", explicit_bucket_boundaries_advisory=seconds
        )
        self.speed = meter.create_histogram(
            "webui.plugin.chat_metrics.generation_rate",
            unit="{token}/s",
            explicit_bucket_boundaries_advisory=(1, 5, 10, 20, 40, 80, 160, 320, 640),
        )

    def complete(self, run, usage):
        attributes = run.attributes
        self.completions.add(1, attributes, self.context)
        self.elapsed.record(monotonic() - run.start, attributes, self.context)
        inputs = _count(usage.get("input_tokens"))
        outputs = _count(usage.get("output_tokens"))
        if inputs is None or outputs is None or usage.get("incomplete"):
            self.missing.add(1, attributes, self.context)
        if usage.get("incomplete"):
            return
        if inputs is not None:
            self.inputs.add(inputs, attributes, self.context)
        if outputs is not None:
            self.outputs.add(outputs, attributes, self.context)
        # Open WebUI sums canonical tokens but not provider timing aliases.
        if run.calls == 1 and outputs and (rate := _speed(usage, outputs)) is not None:
            self.speed.record(rate, attributes, self.context)


class Filter:
    class Valves(BaseModel, validate_assignment=True):
        models: str = Field(
            default="",
            description="Blank exports up to 16 model IDs per process, including custom aliases. "
            "Comma-separated public IDs restrict labels and reserve free slots in list order.",
        )
        tools: str = Field(
            default="",
            description="Blank exports up to 512 registered tool names per process, including server.tool for MCP. "
            "Comma-separated public names restrict labels and reserve free slots in list order.",
        )
        _allowed_models: tuple[str, ...] | None = None
        _allowed_tools: tuple[str, ...] | None = None

        @model_validator(mode="after")
        def reserve_labels(self):
            self._allowed_models = _models.configure(self.models)
            self._allowed_tools = _tools.configure(self.tools)
            return self

    def __init__(self):
        self.valves = self.Valves()
        try:
            self._metrics = _Metrics() if _metrics_enabled() else None
        except Exception:
            # Optional telemetry must never fail plugin loading or expose SDK errors.
            self._metrics = None

    def inlet(self, body: dict, __request__=None, __metadata__=None, __model__=None) -> dict:
        if self._metrics is None or __request__ is None or not isinstance(__metadata__, dict):
            return body
        try:
            # Parallel models share request.state, but each gets its own metadata object.
            state = __request__.state
            runs = getattr(state, "_chat_metrics_runs", None)
            if runs is None:
                runs = state._chat_metrics_runs = {}
            key = id(__metadata__)
            if key in runs or len(runs) >= 32:
                return body
            model = __model__.get("id") if isinstance(__model__, dict) else None
            label = _models.label(model, self.valves._allowed_models)
            run = runs[key] = _Run(monotonic(), {"model": label})
            # An approval pause never reached outlet. Ordinary continuations
            # replay counted calls; compare against Open WebUI's wall-clock started_at.
            approval_resume = __metadata__.get("tool_approval_resume") in ("tools", "model")
            if __metadata__.get("assistant_message_id") and not approval_resume:
                run.tools_since = time()
            self._metrics.requests.add(1, run.attributes, self._metrics.context)
        except Exception:
            self._metrics = None
        return body

    def request(self, body: dict, __request__=None, __metadata__=None) -> dict:
        """Count provider request hooks, including tool retries, without counting new chats."""
        if self._metrics is None or __request__ is None:
            return body
        try:
            run = getattr(__request__.state, "_chat_metrics_runs", {}).get(id(__metadata__))
            if run is not None:
                run.calls += 1
        except Exception:
            self._metrics = None
        return body

    def stream(self, event: dict, __request__=None, __metadata__=None) -> dict:
        if self._metrics is None or __request__ is None:
            return event
        try:
            run = getattr(__request__.state, "_chat_metrics_runs", {}).get(id(__metadata__))
            if run is None or run.first_content or not isinstance(event, dict):
                return event
            if event.get("type") == "response.output_text.delta":
                text = event.get("delta")
            else:
                choices = event.get("choices")
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    return event
                delta = choices[0].get("delta")
                text = delta.get("content") if isinstance(delta, dict) else None
            if isinstance(text, str) and text:
                run.first_content = True
                self._metrics.first.record(monotonic() - run.start, run.attributes, self._metrics.context)
        except Exception:
            self._metrics = None
        return event

    def outlet(self, body: dict, __request__=None, __metadata__=None) -> dict:
        if self._metrics is None or __request__ is None:
            return body
        try:
            runs = getattr(__request__.state, "_chat_metrics_runs", {})
            key = id(__metadata__)
            run = runs.get(key)
            if run is None or not isinstance(body, dict):
                return body
            messages = body.get("messages")
            if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
                return body
            message = messages[-1]
            if message.get("role") != "assistant" or not body.get("id") or message.get("id") != body["id"]:
                return body
            runs[key] = None  # Tombstone for repeated hooks within this request.
            usage = message.get("usage")
            if __metadata__.get("assistant_message_id") or not isinstance(usage, dict):
                usage = {}
            self._metrics.complete(run, usage)
            counts = _tool_counts(message.get("output"), __metadata__, self.valves._allowed_tools, run.tools_since)
            for (name, status), count in counts.items():
                attributes = {**run.attributes, "tool": name, "status": status}
                self._metrics.tool_calls.add(count, attributes, self._metrics.context)
        except Exception:
            self._metrics = None
        return body
