# 06 — CloudWatch metrics: the `HeadroomPilot` namespace

File: `headroom/proxy/bedrock_cloudwatch.py`.

## What this is for

The pilot spec's failure criteria (§5.4) need one alarmable signal this
fork didn't have until now: a sustained *unattributed*-caller rate. If
caller resolution breaks (a client stops sending `x-headroom-caller`, or
`sts:AssumeRole` starts failing), every request still gets signed and
forwarded (see `.ai/05-caller-attribution.md`'s fail-open contract) — but
per-developer conclusions drawn from the pilot become unsafe without
someone noticing. `BedrockCloudWatchMetrics` is that noticing mechanism.

**This is a cross-check, not the source of truth.** AWS's own Bedrock
invocation log (via the assumed-role identity — see `.ai/05`) remains the
authoritative record of who spent what. This module exists so the proxy
can alarm on its own health, not to duplicate that log.

## What's emitted

Two metrics, both under namespace `HeadroomPilot` (`NAMESPACE` in
`bedrock_cloudwatch.py`):

| Metric           | Dimensions                                                 | When recorded                                                                    |
| ---------------- | ---------------------------------------------------------- | -------------------------------------------------------------------------------- |
| `CallerIdentity` | `CallerIdentity=<caller>` or `CallerIdentity=unattributed` | Every completed Bedrock request (invoke, invoke-stream, list-inference-profiles) |
| `Error`          | none                                                       | Only when the forwarded response's `status_code >= 400`                          |

`unattributed` is not a special case in CloudWatch terms — it's just
another value of the `CallerIdentity` dimension, so an alarm on
`CallerIdentity=unattributed`'s request count/rate is a normal CloudWatch
alarm, no custom math needed.

## Why batched, not one `PutMetricData` call per request

CloudWatch bills and rate-limits `PutMetricData` per **API call**, not per
data point — a call accepts up to 1000 `MetricDatum` entries
(`_MAX_DATUMS_PER_CALL`). `record_request()` only appends to an in-memory
list; a background `asyncio.Task` (`_flush_loop`) drains it every
`DEFAULT_FLUSH_INTERVAL_SECONDS` (30s) with a single `put_metric_data()`
call. The request path never touches boto3 or the network for metrics.

## Lifecycle

- **`start(interval_seconds=30.0)`** — launches the flush task. Idempotent:
  calling it on every request (which `bedrock.py`'s
  `_bedrock_cloudwatch_metrics()` does, mirroring the
  `_bedrock_signer()` lazy-cache pattern) is a cheap no-op after the first
  call actually starts the task.
- **`stop()`** — cancels the flush task and drains whatever's left in the
  buffer with one final flush, so a clean shutdown doesn't silently drop
  the last <30s of metrics. Not currently wired into `HeadroomProxy`'s own
  shutdown path — if you add that wiring, this is the method to call.

## Failure handling

A `put_metric_data()` exception (throttling, network error, bad
credentials) is caught, logged as a warning, and the batch is **dropped**
— not re-queued. Re-queuing on a persistent AWS outage would recreate the
exact unbounded-buffer problem batching exists to avoid; the next flush
tick tries again with fresh data instead. Same philosophy as everything
else Bedrock-attribution-related in this fork: a metrics-pipeline failure
must never become a request-path failure.

If the buffer somehow grows past `_MAX_DATUMS_PER_CALL` between flush
ticks (a stuck flush task, or unusually bursty traffic), the **oldest**
points are dropped, not the newest — see
`test_over_cap_truncation_drops_oldest_points` in the test file below.

## Config

`bedrock_cloudwatch_metrics: bool = False` on `ProxyConfig`
(`headroom/proxy/models.py`), wired through the same
CLI-flag/env-var/argparse triple path as `bedrock_sign` and
`bedrock_attribution_role_arn`:

- `--bedrock-cloudwatch-metrics` / `--no-bedrock-cloudwatch-metrics`
  (click, `headroom/cli/proxy.py`)
- `HEADROOM_BEDROCK_CLOUDWATCH_METRICS` (env)
- `--bedrock-cloudwatch-metrics` (argparse, `headroom/proxy/server.py`,
  binary/standalone path)

No effect unless `--bedrock-sign` is also set — there's nothing
Bedrock-specific to measure in gateway mode (the gateway owns signing and
attribution is out of scope there; see `.ai/02-architecture.md`).

## Where it's called from

Both Bedrock handlers in `headroom/proxy/handlers/bedrock.py`, right after
`attributed_caller` is already known from `_sign_if_needed`/
`sign_for_caller` — no extra header parsing, no extra AssumeRole call, just
recording the result that was computed anyway:

- `handle_bedrock_invoke`: both the malformed-body fast path and the main
  compress-then-forward path.
- `handle_bedrock_list_inference_profiles`: after the signed passthrough
  response comes back.

## Tests

`tests/test_proxy/test_bedrock_cloudwatch.py` — pure unit tests against a
fake `cloudwatch` client (no real AWS calls, no proxy app). Covers: the
request path only buffers (never calls AWS synchronously); both metric
shapes (`CallerIdentity` always, `Error` only on failure); `unattributed`
behaves as an ordinary dimension value; buffer clears after a successful
flush and makes no AWS call when empty; a `PutMetricData` failure is
swallowed and the batch dropped (not retried); over-cap truncation drops
the oldest points; `start()` idempotency; `stop()` drains on shutdown.
