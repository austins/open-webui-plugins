import sys
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chat_metrics.functions import chat_metrics as plugin


def request():
    return SimpleNamespace(state=SimpleNamespace())


def reply(usage):
    return {
        "id": "private-message",
        "messages": [
            {"role": "assistant", "id": "old", "usage": {"input_tokens": 999}},
            {"role": "assistant", "id": "private-message", "content": "private-text", "usage": usage},
        ],
    }


@pytest.fixture(autouse=True)
def host_env(monkeypatch):
    env = SimpleNamespace(ENABLE_OTEL=True, ENABLE_OTEL_METRICS=True)
    monkeypatch.setitem(sys.modules, "open_webui.env", env)
    for key, budget in (("budget", plugin._models), ("tool_budget", plugin._tools)):
        monkeypatch.setattr(budget, "labels", set())
        monkeypatch.setattr(plugin._registry, key, (budget.labels, budget.lock))
    return env


@pytest.fixture
def chat(monkeypatch):
    meter = Mock()
    instruments = {}

    def create(name, **options):
        assert name not in instruments
        instruments[name] = Mock()
        return instruments[name]

    meter.create_counter.side_effect = meter.create_histogram.side_effect = create
    api = Mock()
    api.metrics.get_meter.return_value = meter
    monkeypatch.setitem(sys.modules, "opentelemetry", api)
    monkeypatch.setitem(sys.modules, "opentelemetry.context", Mock())
    filter_ = plugin.Filter()
    return filter_, instruments


@pytest.mark.parametrize("otel,metrics", [(False, False), (False, True), (True, False)])
def test_disabled_host_skips_instruments_labels_and_hook_work(host_env, monkeypatch, otel, metrics):
    host_env.ENABLE_OTEL = otel
    host_env.ENABLE_OTEL_METRICS = metrics
    instruments, clock = Mock(), Mock()
    monkeypatch.setattr(plugin, "_Metrics", instruments)
    monkeypatch.setattr(plugin, "monotonic", clock)
    f = plugin.Filter()
    f.valves = f.Valves(models="vendor/model", tools="atlas.lookup")
    req, meta = request(), {}
    body = reply({"input_tokens": 3, "output_tokens": 2})
    event = {"choices": [{"delta": {"content": "answer"}}]}
    assert f.inlet(body, req, meta, {"id": "vendor/model"}) is body
    assert f.request(body, req, meta) is body
    assert f.stream(event, req, meta) is event
    assert f.outlet(body, req, meta) is body
    instruments.assert_not_called()
    clock.assert_not_called()
    assert not plugin._models.labels and not plugin._tools.labels
    assert not vars(req.state)


def test_parallel_runs_replays_and_hot_path(chat, monkeypatch):
    f, instruments = chat
    f.valves.models = "alpha, beta"
    clock = Mock(side_effect=[10, 11, 12, 14, 18])
    monkeypatch.setattr(plugin, "monotonic", clock)
    req = request()
    a, b = {"user_id": "private-user"}, {"chat_id": "private-chat"}
    body = {"model": "private-model", "messages": [{"content": "private-text"}], "tools": ["private-tool"]}
    event = {"choices": [{"delta": {"content": "private-content"}}], "usage": {"output_tokens": 99}}
    result = reply({"input_tokens": 0, "output_tokens": 12, "eval_count": 12, "eval_duration": 500_000_000})
    before = deepcopy((body, event, result, a, b))
    for meta, model in ((a, "alpha"), (a, "alpha"), (b, "private-model")):
        assert f.inlet(body, req, meta, {"id": model}) is body
    assert f.request(body, req, a) is body
    assert "private" not in repr(vars(req.state))
    for delta in ({"role": "assistant"}, {"content": ""}, {"reasoning": "private"}, {"tool_calls": [{}]}):
        f.stream({"choices": [{"delta": delta}]}, req, a)
    f.stream({"choices": [], "usage": {"output_tokens": 99}}, req, a)
    for _ in range(10_000):
        assert f.stream(event, req, a) is event
    assert clock.call_count == 3
    assert f.outlet(reply({}), req, b)
    assert f.outlet(result, req, a) is result
    f.outlet(result, req, a)
    f.outlet(result, request(), a)
    f.inlet(body, req, a)
    assert (body, event, result, a, b) == before
    context = f._metrics.context
    alpha, other = {"model": "alpha"}, {"model": "other"}
    for name in ("requests", "completions"):
        calls = instruments["webui.plugin.chat_metrics." + name].add.call_args_list
        assert len(calls) == 2
        assert {c.args[1]["model"] for c in calls} == {"alpha", "other"}
    assert [c.args for c in f._metrics.elapsed.record.call_args_list] == [(3, other, context), (8, alpha, context)]
    f._metrics.first.record.assert_called_once_with(2, alpha, context)
    f._metrics.speed.record.assert_called_once_with(24, alpha, context)
    f._metrics.inputs.add.assert_called_once_with(0, alpha, context)
    f._metrics.outputs.add.assert_called_once_with(12, alpha, context)
    f._metrics.missing.add.assert_called_once_with(1, other, context)
    assert all("private" not in repr(i.mock_calls) for i in instruments.values())


@pytest.mark.parametrize(
    "metadata,usage,inputs,outputs,missing",
    [
        ({}, {"input_tokens": 8, "output_tokens": 2}, [8], [2], 0),
        ({}, {"input_tokens": 8, "output_tokens": False}, [8], [], 1),
        ({}, {"input_tokens": -1, "output_tokens": 0}, [], [0], 1),
        ({}, {"input_tokens": 8, "output_tokens": 2, "incomplete": True}, [], [], 1),
        ({"assistant_message_id": "prior"}, {"input_tokens": 8, "output_tokens": 2}, [], [], 1),
        ({}, None, [], [], 1),
    ],
)
def test_non_streaming_current_message_only(chat, metadata, usage, inputs, outputs, missing):
    f, _ = chat
    req = request()
    f.inlet({"stream": False}, req, metadata)
    f.request({}, req, metadata)
    f.outlet({"id": "different", "messages": reply({})["messages"]}, req, metadata)
    f.outlet(reply(usage), req, metadata)
    m = f._metrics
    assert m.completions.add.call_count == 1
    assert [c.args[0] for c in m.inputs.add.call_args_list] == inputs
    assert [c.args[0] for c in m.outputs.add.call_args_list] == outputs
    assert m.missing.add.call_count == missing
    m.first.record.assert_not_called()
    m.speed.record.assert_not_called()


def test_responses_delta_and_tool_loop(chat):
    f, _ = chat
    req, meta = request(), {}
    f.inlet({}, req, meta)
    f.request({}, req, meta)
    f.stream({"type": "response.reasoning_text.delta", "delta": "thought"}, req, meta)
    f._metrics.first.record.assert_not_called()
    f.stream({"type": "response.output_text.delta", "delta": "answer"}, req, meta)
    f.request({}, req, meta)
    f.outlet(reply({"input_tokens": 10, "output_tokens": 4, "predicted_n": 4, "predicted_ms": 200}), req, meta)
    assert f._metrics.first.record.call_count == f._metrics.requests.add.call_count == 1
    assert f._metrics.outputs.add.call_args.args[0] == 4
    f._metrics.speed.record.assert_not_called()


def tool_reply(*names):
    body = reply(None)
    output = body["messages"][-1]["output"] = []
    for index, name in enumerate(names):
        call_id = f"private-call-{index}"
        output.extend([
            {"type": "function_call", "call_id": call_id, "name": name, "arguments": "private-args"},
            {"type": "function_call_output", "call_id": call_id, "output": "private-result", "status": "completed"},
        ])
    return body


def test_missing_and_invalid_tool_statuses_count_as_unknown_but_rejections_are_excluded(chat):
    f, _ = chat
    req = request()
    meta = {"tools": {"search_web": {}}}
    body = tool_reply(*(["search_web"] * 4))
    results = body["messages"][-1]["output"][1::2]
    del results[0]["status"]
    results[1]["status"] = "private-status"
    results[2]["status"] = []
    results[3]["status"] = "rejected"
    f.inlet({}, req, meta)
    f.outlet(body, req, meta)
    f._metrics.tool_calls.add.assert_called_once_with(
        3, {"model": "other", "tool": "search_web", "status": "unknown"}, f._metrics.context
    )


def test_tool_calls_use_resolved_server_and_only_current_results(chat):
    f, instruments = chat
    req = request()
    first, second = object(), object()
    meta = {
        "tools": {
            "north_hub_get_item": {"type": "mcp", "client": first},
            "south-hub_get_item": {"type": "mcp", "client": second},
            "search_web": {"type": "builtin"},
        },
        "mcp_clients": {"north": object(), "north_hub": first, "south-hub": second},
    }
    body = tool_reply("north_hub_get_item", "south-hub_get_item", "north_hub_get_item", "search_web")
    body["messages"][0]["output"] = tool_reply("search_web")["messages"][-1]["output"]
    output = body["messages"][-1]["output"]
    output[0]["provider_function"] = {"name": "call_tool"}
    output[1]["status"] = "failed"
    output.extend([
        *output[:2],
        {"type": "function_call", "call_id": "unanswered", "name": "search_web"},
        {"type": "function_call_output", "call_id": "orphan"},
        {"type": "function_call", "call_id": "preload", "name": "search_web", "hidden": True},
        {"type": "function_call_output", "call_id": "preload"},
        {"type": "function_call", "call_id": [], "name": "search_web"},
        {"type": "function_call_output", "call_id": []},
        None,
    ])
    before = deepcopy(body)
    f.inlet({}, req, meta, {"id": "alpha"})
    f.request({}, req, meta)
    f.request({}, req, meta)
    assert f.outlet(body, req, meta) is body
    f.outlet(body, req, meta)
    meta["assistant_message_id"] = "prior"
    req = request()
    f.inlet({}, req, meta)
    f.outlet(body, req, meta)
    assert body == before
    calls = instruments["webui.plugin.chat_metrics.tool_calls"].add.call_args_list
    assert [c.args for c in calls] == [
        (1, {"model": "alpha", "tool": "north_hub.get_item", "status": "failed"}, f._metrics.context),
        (1, {"model": "alpha", "tool": "south-hub.get_item", "status": "completed"}, f._metrics.context),
        (1, {"model": "alpha", "tool": "north_hub.get_item", "status": "completed"}, f._metrics.context),
        (1, {"model": "alpha", "tool": "search_web", "status": "completed"}, f._metrics.context),
    ]
    assert all("private" not in repr(i.mock_calls) for i in instruments.values())
    assert "private" not in repr(vars(req.state))


def test_tool_allowlist_applies_to_exported_names_and_rejects_unknown_names(chat):
    f, _ = chat
    client = object()
    meta = {
        "tools": {"atlas_lookup": {"type": "mcp", "client": client}, "search_web": {}, "bad/name": {}},
        "mcp_clients": {"atlas": client},
    }
    for config, expected in (
        ("", {"atlas.lookup": 1, "search_web": 1, "other": 3}),
        (" atlas.lookup, private_text, bad/name ", {"atlas.lookup": 1, "other": 4}),
        (" , bad/name ", {"other": 5}),
    ):
        f.valves.tools = config
        req = request()
        f.inlet({}, req, meta)
        f.outlet(tool_reply("atlas_lookup", "search_web", "bad/name", "private_text", []), req, meta)
        counter = f._metrics.tool_calls.add
        assert {c.args[1]["tool"]: c.args[0] for c in counter.call_args_list} == expected
        counter.reset_mock()


def test_shortened_mcp_name_keeps_server_prefix_and_hash(chat):
    f, _ = chat
    client = object()
    server = "s" * 56
    alias = server[:55] + "_1234abcd"
    meta = {"tools": {alias: {"type": "mcp", "client": client}}, "mcp_clients": {server: client}}
    req = request()
    f.inlet({}, req, meta)
    f.outlet(tool_reply(alias), req, meta)
    f._metrics.tool_calls.add.assert_called_once_with(
        1, {"model": "other", "tool": server[:55] + ".1234abcd", "status": "completed"}, f._metrics.context
    )


def test_continuation_counts_only_new_tool_executions(chat, monkeypatch):
    f, _ = chat
    monkeypatch.setattr(plugin, "time", lambda: 100)
    req, meta = request(), {"assistant_message_id": "prior", "tools": {"search_web": {}}}
    body = tool_reply("search_web", "search_web", "search_web")
    output = body["messages"][-1]["output"]
    output[0]["started_at"] = 90
    output[2]["started_at"] = 101.5
    f.inlet({}, req, meta)
    f.outlet(body, req, meta)
    f._metrics.tool_calls.add.assert_called_once_with(
        1, {"model": "other", "tool": "search_web", "status": "completed"}, f._metrics.context
    )


@pytest.mark.parametrize("resume", ["tools", "model"])
def test_approval_resume_counts_paused_reply_once_without_rejections(chat, resume):
    f, _ = chat
    req = request()
    meta = {"assistant_message_id": "prior", "tool_approval_resume": resume, "tools": {"search_web": {}}}
    body = tool_reply("search_web", "search_web", "search_web")
    output = body["messages"][-1]["output"]
    output[0]["started_at"] = 90
    output[2]["approved"] = True
    output[4]["status"] = output[5]["status"] = "rejected"
    f.inlet({}, req, meta)
    f.outlet(body, req, meta)
    f.outlet(body, req, meta)
    f._metrics.tool_calls.add.assert_called_once_with(
        2, {"model": "other", "tool": "search_web", "status": "completed"}, f._metrics.context
    )


def label(f, model):
    f.inlet({"model": "body-alias"}, request(), {}, {"id": model})
    return f._metrics.requests.add.call_args.args[1]["model"]


def test_automatic_labels_use_only_valid_host_ids(chat):
    f, _ = chat
    for model in (None, 3, [], "", " x", "x\n", "-x", "x@y", "a" * 65, "caf\u00e9", "other"):
        assert label(f, model) == "other"
    for model in ("a", "A-1.b_c:8", "a" * 64):
        assert label(f, model) == model
    for config in ("beta", " , , ", "not valid", "x//y", ",".join(["beta"] * 16 + ["a"])):
        f.valves.models = config
        assert label(f, "a") == "other"
    f.valves.models = " beta, a "
    assert label(f, "a") == "a"


def test_slash_separated_ids_in_both_modes(chat):
    f, _ = chat
    valid = ("vendor/model", "hf.co/org/model:8b", "v/" + "a" * 62)
    invalid = (
        "/model", "vendor/", "a//b", "a/./b", "a/../b", "a/b c", "a/b?c", "a/b#c",
        "https://example.com/model", "file:/model", "v/" + "a" * 63,
    )
    for config in ("", ",".join(valid + invalid)):
        f.valves.models = config
        for model in valid:
            assert label(f, model) == model
        for model in invalid:
            assert label(f, model) == "other"
    assert label(f, "vendor/unlisted") == "other"


def test_allowlist_reserves_slots_before_first_use_across_instances(chat, monkeypatch):
    automatic, _ = chat
    monkeypatch.setattr(plugin, "_Metrics", lambda: automatic._metrics)
    restricted = plugin.Filter()
    restricted.valves = restricted.Valves(models="other, bad//id, alpha, alpha, vendor/beta")
    for i in range(14):
        assert label(automatic, f"m{i}") == f"m{i}"
    assert label(automatic, "overflow") == "other"
    assert label(restricted, "vendor/beta") == "vendor/beta"
    assert label(restricted, "alpha") == "alpha"
    assert label(restricted, "m0") == "other"


def test_allowlist_changes_reserve_only_remaining_slots_in_order(chat):
    f, _ = chat
    for i in range(15):
        assert label(f, f"m{i}") == f"m{i}"
    f.valves.models = "m0, first, second"
    assert label(f, "second") == "other"
    assert label(f, "first") == "first"
    f.valves.models = "second"
    assert label(f, "first") == "other"
    assert label(f, "second") == "other"
    f.valves.models = ""
    assert label(f, "first") == "first"
    assert label(f, "m0") == "m0"


def test_process_cap_survives_reloads_and_valve_changes(chat, monkeypatch):
    f, _ = chat
    f.valves.tools = "reserved"
    f.valves.tools = ""
    names = [f"tool_{i}" for i in range(512)]
    meta = {"tools": dict.fromkeys([*names, "reserved"], {})}
    req = request()
    f.inlet({}, req, meta)
    f.outlet(tool_reply(*names), req, meta)
    calls = f._metrics.tool_calls.add.call_args_list
    assert [c.args[1]["tool"] for c in calls] == [*names[:-1], "other"]
    assert label(f, "other") == "other"
    for i in range(16):
        assert label(f, f"m{i}") == f"m{i}"
    monkeypatch.setattr(plugin, "_Metrics", lambda: f._metrics)
    second = plugin.Filter()
    second.valves.models = "m0,extra"
    assert label(second, "extra") == "other"
    assert label(second, "m1") == "other"
    assert label(second, "m0") == "m0"
    spec = spec_from_file_location("filter_copy", plugin.__file__)
    module = module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_Metrics", lambda: f._metrics)
    reloaded = module.Filter()
    assert label(reloaded, "extra") == "other"
    assert label(reloaded, "m15") == "m15"
    reloaded.valves.tools = "tool_511, reserved"
    req = request()
    reloaded.inlet({}, req, meta)
    reloaded.outlet(tool_reply("tool_511", "reserved"), req, meta)
    assert [c.args[1]["tool"] for c in calls[-2:]] == ["other", "reserved"]


def test_bounded_state_and_labels(chat):
    f, _ = chat
    f.valves.models = ",".join(f"model{i}" for i in range(40))
    req = request()
    metadata = [{} for _ in range(50)]
    for i, meta in enumerate(metadata):
        f.inlet({}, req, meta, {"id": f"model{i}"})
    assert len(req.state._chat_metrics_runs) == 32
    assert len({c.args[1]["model"] for c in f._metrics.requests.add.call_args_list}) == 17


def test_failures_never_escape_or_log(chat, monkeypatch, caplog):
    f, _ = chat
    req, meta = request(), {}
    f.inlet({}, req, meta)
    f._metrics.first.record.side_effect = RuntimeError("private-error")
    event = {"type": "response.output_text.delta", "delta": "private-text"}
    assert f.stream(event, req, meta) is event
    body = reply({})
    assert f.outlet(body, req, meta) is body
    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    disabled = plugin.Filter()
    assert disabled.inlet(body, req, meta) is body
    assert disabled.stream(event, req, meta) is event
    assert disabled.outlet(body, req, meta) is body
    assert "private" not in caplog.text


def test_sdk_does_not_link_sampled_span(monkeypatch):
    sdk = pytest.importorskip("opentelemetry.sdk.metrics")
    from opentelemetry import metrics, trace
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    provider = sdk.MeterProvider(metric_readers=[reader], exemplar_filter=sdk.AlwaysOnExemplarFilter())
    monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
    try:
        span = trace.NonRecordingSpan(trace.SpanContext(42, 99, False, trace.TraceFlags(1)))
        with trace.use_span(span):
            f = plugin.Filter()
            req, meta = request(), {"tools": {"search_web": {"type": "builtin"}}}
            f.valves.models = "alpha"
            f.inlet({}, req, meta, {"id": "private-model"})
            f.request({}, req, meta)
            f.stream({"type": "response.output_text.delta", "delta": "private"}, req, meta)
            body = tool_reply("search_web", "search_web")
            body["messages"][-1]["usage"] = {
                "input_tokens": 8, "output_tokens": 4, "predicted_n": 4, "predicted_ms": 200
            }
            f.outlet(body, req, meta)
        data = reader.get_metrics_data().resource_metrics[0].scope_metrics[0]
        points = {m.name: m.data.data_points[0] for m in data.metrics}
        assert points["webui.plugin.chat_metrics.generation_rate"].sum == 20
        assert all(not e.span_id and not e.trace_id for p in points.values() for e in p.exemplars)
        tools = points.pop("webui.plugin.chat_metrics.tool_calls")
        assert tools.attributes == {"model": "other", "tool": "search_web", "status": "completed"}
        assert tools.value == 2
        assert all(p.attributes == {"model": "other"} for p in points.values())
    finally:
        provider.shutdown()
