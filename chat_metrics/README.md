# Chat Metrics

[Chat Metrics](functions/chat_metrics.py) counts chat requests, replies and tool calls, tracks token usage and measures how long replies take. It requires Open WebUI 0.14.3 or later and works without other plugins.

The filter uses Open WebUI's global OpenTelemetry `MeterProvider`. Open WebUI pushes the metrics to your collector over OTLP. There's no separate exporter to configure or endpoint to scrape.

## Setup

If Open WebUI already exports metrics over OTLP, skip to step 3. You can leave tracing and log export off.

1. Set `ENABLE_OTEL=True` and `ENABLE_OTEL_METRICS=True` in Open WebUI's environment.
2. Set `OTEL_METRICS_OTLP_SPAN_EXPORTER` to `grpc` or `http`. Set `OTEL_METRICS_EXPORTER_OTLP_ENDPOINT` to your collector's metrics endpoint. For HTTP, include `/v1/metrics` in the URL. Restart Open WebUI after changing the environment.
3. In Admin Settings > Functions, install the filter. If model aliases, MCP server IDs or tool names could reveal private information, set the `models` and `tools` valves before enabling it. Enable the filter globally or for selected models. For API calls, leave `ENABLE_API_OUTLET_FILTERS=True` so the filter can count replies.
4. Send a chat message and look for `webui.plugin.chat_metrics.requests` in your collector after the next export. Open WebUI exports every 10 seconds by default (`OTEL_METRICS_EXPORT_INTERVAL_MILLIS=10000`). Your collector may change metric names and units or add counter suffixes for Prometheus.

Open WebUI reads `ENABLE_OTEL` and `ENABLE_OTEL_METRICS` at startup. If either is off, the filter creates no instruments, reserves no labels and returns each request or event unchanged without timing it. You can leave the filter enabled. Restart Open WebUI after changing either flag. You don't need to reinstall the filter.

## Grouping by model

By default, the filter exports model IDs automatically. **Custom model aliases can appear in your metrics.** If users can name models or the IDs contain private information, set the `models` valve to a comma-separated list of public IDs, such as `alpha,beta:8b`.

Leave `models` blank for automatic labeling. With a nonblank list, only exact matches among the first 16 entries qualify. If none are valid, every model gets `other`. To group all models under `other` deliberately, set `models` to `other`.

All metrics use the `model` attribute. The filter reads `__model__["id"]` at `inlet`. If Open WebUI has already resolved a router, this can be the selected backend rather than the requested model. Routing after `inlet` won't change the label.

IDs can include a provider or namespace, such as `vendor/model` or `hf.co/org/model:8b`. The entire ID must fit in 64 characters. Each slash-separated part must start with an ASCII letter or digit. The rest can include ASCII letters, digits, dots, underscores and hyphens. The final part can also contain colons. URLs, empty parts, whitespace and invalid or missing IDs fall back to `other`. The filter never truncates IDs.

All filter instances in a worker process share 16 slots. `other` doesn't take a slot. Automatic labeling assigns slots as requests arrive. When Open WebUI loads an allowlist, the filter reserves free slots for valid IDs in list order, even before those models receive requests. Duplicates don't take extra slots.

Set `models` before enabling the filter if you need to guarantee space for specific IDs. For example, if automatic labeling has already used 15 slots, only the first untracked ID on your list gets the remaining slot. Changing the list or reloading the filter doesn't release slots. Restart the worker to reset them. A stricter list applies to subsequent requests but can't erase labels already recorded by the SDK or collector.

## Grouping by tool

`tool_calls` groups calls by `model`, `tool` and `status`. Sum across models for per-tool status totals. By default, the filter exports registered tool names as they're called. Built-in tools keep their names, such as `search_web`. MCP tools use `server.tool`, so `north_hub.get_item` and `south-hub.get_item` count separately. The filter matches the MCP client to its server rather than guessing where to split underscores. If it can't match the prefix, it keeps Open WebUI's registered name.

The filter reads `status` from the matching `function_call_output`. It keeps `completed` and `failed`, skips `rejected`, and groups missing or unrecognized values under `unknown`. Open WebUI detects some errors from the result text, so `completed` doesn't guarantee the tool succeeded.

Set `tools` to a comma-separated list of public labels, such as `north_hub.get_item,search_web`, to restrict exports. Use `other` to count all calls without naming any tools. The same reservation and restart rules as `models` apply, with a separate budget of 512 names per worker. Only the first 512 entries qualify. Unregistered, invalid, unlisted and overflow names count under `other`.

Labels use Open WebUI's registered spelling, including any sanitization or shortening. If the server ID alone fills the first 55 characters of a shortened alias, the label uses that prefix followed by a dot and Open WebUI's eight-character hash. Names can contain ASCII letters, digits, underscores and hyphens, with one optional dot between parts, up to 64 characters total.

## Measurements

Open WebUI calls `inlet` when a model run starts, `stream` for each streamed event and `outlet` when it has a reply. Both streaming and non-streaming requests can reach `outlet`.

| OTLP name | Kind and unit | When recorded |
| --- | --- | --- |
| `webui.plugin.chat_metrics.requests` | Counter, `1` | Once per model run at `inlet`. Tool calls don't add requests. |
| `webui.plugin.chat_metrics.completions` | Counter, `1` | Once when `outlet` sees the matching assistant reply. |
| `webui.plugin.chat_metrics.tool_calls` | Counter, `1` | Once per distinct visible tool call with a matching result in that reply, grouped by model, tool and status. Rejected calls don’t count. |
| `webui.plugin.chat_metrics.input_tokens` | Counter, `{token}` | Input tokens the provider reported for the reply. |
| `webui.plugin.chat_metrics.output_tokens` | Counter, `{token}` | Output tokens the provider reported for the reply. |
| `webui.plugin.chat_metrics.missing_usage` | Counter, `1` | Once per reply with missing, invalid or incomplete usage, including continuations. |
| `webui.plugin.chat_metrics.duration` | Histogram, `s` | Elapsed time between `inlet` and `outlet`, including preprocessing and tool calls. |
| `webui.plugin.chat_metrics.time_to_first_content` | Histogram, `s` | Time between `inlet` and the first nonempty chunk of streamed text. |
| `webui.plugin.chat_metrics.generation_rate` | Histogram, `{token}/s` | Output tokens per second of provider-reported generation time. |

### Interpreting the counts

Open WebUI routes machine agents outside the normal chat filter pipeline ([verified in the 0.14.3 source](https://github.com/open-webui/open-webui/blob/v0.14.3/backend/open_webui/main.py#L1733-L1752)), so the filter doesn't count those runs. The filter itself doesn't exclude machine agents. Regular model runs still count in folders or when using machine tools.

A completion doesn't guarantee success. A pause, cancellation, error or skipped hook can leave a request without a matching reply. Don't use the difference between requests and completions to count errors or active requests.

The filter matches `function_call` and `function_call_output` by call ID in the current reply's structured `output`. Two calls to the same tool with different IDs count twice. These are recorded attempts, not proof of execution: Open WebUI can return an error before running a tool. Hidden calls, rejected approvals, unanswered requests and replies without structured results don't count.

An approval pause doesn't reach `outlet`, so the filter counts the paused reply when it resumes and finishes. On an ordinary continuation, the filter counts only calls whose `started_at` timestamp is at or after `inlet`, to avoid counting earlier results again. Calls without a start time don't count on those continuations.

Open WebUI [combines usage across tool calls](https://github.com/open-webui/open-webui/blob/v0.14.3/backend/open_webui/utils/response.py). The filter reads `usage.input_tokens` and `usage.output_tokens` once from the matching reply at `outlet`. It ignores earlier messages and usage updates in the stream.

A reported zero counts. If only one count is valid, the filter records it and increments `missing_usage`. If Open WebUI marks usage as incomplete, the filter skips both counts and the generation rate. It does the same for continuations because their totals can include tokens already counted.

### Interpreting the timings

The filter uses a monotonic clock and measures first content when it receives a nonempty string in `choices[0].delta.content` or a `response.output_text.delta` event. This can differ from when the model generated the first token or the browser displayed it. Inline reasoning counts as reply text. Separate reasoning and tool events don't count. Non-streaming replies have no first-content measurement.

The filter reports generation rate only for runs with one provider request. It divides Ollama's `eval_count` by `eval_duration` (nanoseconds) or llama.cpp's `predicted_n` by `predicted_ms` (milliseconds), converting the duration to seconds. Both values must be positive and the count must match the reported output tokens. The filter never estimates speed from HTTP latency or total chat duration.

## Privacy and overhead

The filter doesn't store or export user, chat, session or message IDs, message text, attachments, tool arguments, tool results, URLs, headers or credentials. It uses call IDs only within `outlet` and never exports them. It records measurements outside the active trace so exemplars can't link back to a request. Check what Open WebUI and your collector add separately, including resource attributes.

Open WebUI's [middleware](https://github.com/open-webui/open-webui/blob/v0.14.3/backend/open_webui/utils/middleware.py) passes the same per-model metadata object to each [filter hook](https://github.com/open-webui/open-webui/blob/v0.14.3/backend/open_webui/utils/filter.py). The filter uses the object's identity to track up to 32 model runs per HTTP request, even when `outlet` runs in a separate task. It keeps only timing, flags, a call count and the allowed model label. Finished runs keep their slot to prevent duplicate counts. Separate `/api/chat/completed` requests lack the original state, so the filter ignores them.

The hooks run synchronously without I/O, background tasks or payload copies. After the first text chunk, the filter only checks request state. Open WebUI still has to dispatch the hooks and parse the stream, and the SDK aggregates measurements in memory. If the SDK is unavailable, chats continue without metrics. If recording throws an exception, that filter instance stops recording without logging the error or interrupting the chat.

With classic Prometheus histograms and the filter's bucket settings, metrics other than `tool_calls` add up to 45 series per model per target, or 765 for 16 IDs plus `other`. The tool counter allows 1,539 combinations per model (512 names plus `other`, each with 3 statuses), or 26,163 possible combinations across all 17 model labels. Only observed combinations count.

OpenTelemetry Python SDK 1.45.2 defaults to 2,000 distinct attribute combinations for the tool counter. It counts additional combinations together under `otel.metric.overflow=true` without `model`, `tool` or `status`. Grouped totals can therefore undercount. To stay below the limit with three model labels, for example, allowlist 200 tools: including `other` for tools, that's at most 1,809 combinations. Count `other` as an additional model label if it occurs. Replicas, extra exporter labels and different names admitted after restarts can increase storage use.

## Updating or removing the filter

If you rename a metric or disable or remove the filter, Open WebUI's shared OpenTelemetry SDK may keep exporting the same cumulative values under the original metric names.

Restart Open WebUI to clear those instruments from memory in all worker processes. A restart doesn't delete historical data. Your metrics backend's retention policy determines how long it keeps that data.

## Testing

To run the privacy test with Open WebUI's pinned OpenTelemetry SDK, add `--with opentelemetry-sdk==1.45.2` before `pytest` in the [repository test command](../README.md#tests). The test uses an in-memory reader and needs no collector.
