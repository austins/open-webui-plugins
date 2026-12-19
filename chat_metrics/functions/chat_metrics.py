"""
title: Chat Metrics
description: Records chat counts, provider token usage and timings when Open WebUI's OpenTelemetry metrics are enabled. Exports model IDs by default; set models to restrict labels.
version: 1.0.1
required_open_webui_version: 0.14.3
"""

import re
import sys
from dataclasses import dataclass
from math import isfinite
from threading import Lock
from time import monotonic
from types import ModuleType

from pydantic import BaseModel, Field, model_validator


# Open WebUI loads each copy under a unique module name. Keep one label budget
# for the lifetime of the process, just like the SDK's cumulative series.
_registry_name = "_open_webui_plugin_chat_metrics"
_registry = sys.modules.setdefault(_registry_name, ModuleType(_registry_name))
_labels, _label_lock = vars(_registry).setdefault("budget", (set(), Lock()))
_MODEL_ID = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_.-]*/)*[A-Za-z0-9][A-Za-z0-9_.:-]*")
_MAX_LABELS = 16


def _metrics_enabled() -> bool:
    try:
        from open_webui.env import ENABLE_OTEL, ENABLE_OTEL_METRICS
    except ImportError:
        return False
    return ENABLE_OTEL and ENABLE_OTEL_METRICS


def _valid_model(model) -> bool:
    return type(model) is str and len(model) <= 64 and model != "other" and _MODEL_ID.fullmatch(model) is not None


def _reserve_labels(models: tuple[str, ...]) -> None:
    if len(_labels) >= _MAX_LABELS or not _label_lock.acquire(blocking=False):
        return
    try:
        for model in models:
            if len(_labels) >= _MAX_LABELS:
                break
            _labels.add(model)
    finally:
        _label_lock.release()


def _model_label(model, allowed: tuple[str, ...] | None) -> str:
    if not _valid_model(model) or (allowed is not None and model not in allowed):
        return "other"
    if model not in _labels:
        # Retry the full list in order if the lock was busy during configuration.
        _reserve_labels(allowed if allowed is not None else (model,))
    return model if model in _labels else "other"


@dataclass(slots=True)
class _Run:
    start: float
    attributes: dict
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
        _allowed: tuple[str, ...] | None = None

        @model_validator(mode="after")
        def reserve_models(self):
            if not self.models.strip() or not _metrics_enabled():
                self._allowed = None
            else:
                # An invalid nonblank list must stay restrictive, even if nothing qualifies.
                self._allowed = tuple(
                    name for entry in self.models.split(",", _MAX_LABELS)[:_MAX_LABELS]
                    if _valid_model(name := entry.strip())
                )
                _reserve_labels(self._allowed)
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
            label = _model_label(model, self.valves._allowed)
            run = runs[key] = _Run(monotonic(), {"model": label})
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
        except Exception:
            self._metrics = None
        return body
