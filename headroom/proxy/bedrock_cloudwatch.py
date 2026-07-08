"""CloudWatch metrics for the Bedrock pilot (``HeadroomPilot`` namespace).

The pilot spec (§5.4) needs two signals visible in CloudWatch, independent
of anything AWS's own Bedrock invocation log reports (that log is the
source of truth for cost attribution — see ``.ai/05-caller-attribution.md``;
this module is a proxy-side cross-check and alerting surface, not a second
source of truth):

1. ``Error`` — the proxy's own request-failure rate.
2. ``CallerIdentity`` — a request-count metric dimensioned by the resolved
   caller (or ``"unattributed"``), so an alarm can fire when the
   unattributed rate crosses a threshold (§5.4: sustained >5% means caller
   resolution itself is broken and per-identity conclusions from the pilot
   are unsafe to draw — investigate before trusting them, though aggregate
   $ measurement remains valid since unattributed traffic is still signed
   and forwarded, just under the base credential chain).

Batches metric data points in memory and flushes on a fixed interval via
``boto3``'s ``cloudwatch`` client, rather than one ``PutMetricData`` call
per request — CloudWatch bills and rate-limits per API call, not per data
point (up to 1000 points per call), so per-request calls would be both
slower on the request path and needlessly expensive at pilot-traffic
volumes. Never on the request path directly: ``record()`` only appends to
an in-memory buffer; the periodic flush task does the actual AWS call.

Fails open like everything else in the pilot's Bedrock code: a
``PutMetricData`` failure is logged and the buffer is retried on the next
flush tick, never raised, never affects request handling.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

logger = logging.getLogger("headroom.proxy")

NAMESPACE = "HeadroomPilot"

# CloudWatch's own per-call cap (PutMetricData accepts up to 1000
# MetricDatum entries per request) — batch up to this many before a flush
# tick sends more than one call.
_MAX_DATUMS_PER_CALL = 1000

# How often the background flush task drains the buffer, by default.
# Short enough that an unattributed-rate alarm (typically a 5min CloudWatch
# alarm period) sees fresh data every evaluation period; long enough that
# even busy pilot traffic doesn't call PutMetricData more than a few times
# a minute.
DEFAULT_FLUSH_INTERVAL_SECONDS = 30.0


@dataclass(frozen=True)
class _Datum:
    metric_name: str
    value: float
    dimensions: tuple[tuple[str, str], ...]
    timestamp: float  # unix seconds


class BedrockCloudWatchMetrics:
    """Buffers Bedrock pilot metrics and flushes them to CloudWatch on an interval.

    One instance per proxy process, held by ``BedrockHandlerMixin`` the same
    way ``BedrockSigner`` is (see ``bedrock.py``'s ``_bedrock_signer()`` for
    the analogous lazy-cache pattern). Construction never touches the
    network or boto3 — that only happens when ``start()`` launches the flush
    task, and when a flush tick actually runs.
    """

    def __init__(self, region: str, profile: str | None = None) -> None:
        self._region = region
        self._profile = profile
        self._buffer: list[_Datum] = []
        self._lock = asyncio.Lock()
        self._flush_task: asyncio.Task[None] | None = None
        self._client = None  # lazily constructed boto3 cloudwatch client

    def start(self, interval_seconds: float = DEFAULT_FLUSH_INTERVAL_SECONDS) -> None:
        """Launch the periodic flush task, once, idempotently.

        Safe to call on every request (cheap no-op after the first call) —
        callers don't need to coordinate a single startup hook. Requires a
        running event loop; call from within an async handler or the
        proxy's own startup, not at import time.
        """
        if self._flush_task is not None and not self._flush_task.done():
            return
        self._flush_task = asyncio.create_task(
            self._flush_loop(interval_seconds), name="headroom-bedrock-cloudwatch-flush"
        )

    async def stop(self) -> None:
        """Cancel the flush task and drain any remaining buffered data.

        Called from the proxy's own shutdown path so a clean exit doesn't
        drop the last <interval_seconds> of metrics.
        """
        if self._flush_task is not None:
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
            self._flush_task = None
        await self._flush_once()

    def record_request(self, *, caller_identity: str, error: bool) -> None:
        """Record one completed Bedrock request's attribution + error outcome.

        Non-blocking, non-awaitable — just appends to the in-memory buffer.
        Call this from the request path unconditionally; the cost of an
        unbounded buffer growing between flush ticks under a stuck flush
        task is bounded by ``_MAX_DATUMS_PER_CALL`` truncation in
        ``_flush_once`` (older data points are dropped, not the request).
        """
        now = time.time()
        self._buffer.append(
            _Datum(
                metric_name="CallerIdentity",
                value=1.0,
                dimensions=(("CallerIdentity", caller_identity),),
                timestamp=now,
            )
        )
        if error:
            self._buffer.append(
                _Datum(metric_name="Error", value=1.0, dimensions=(), timestamp=now)
            )

    async def _flush_loop(self, interval_seconds: float) -> None:
        try:
            while True:
                await asyncio.sleep(interval_seconds)
                await self._flush_once()
        except asyncio.CancelledError:
            raise

    async def _flush_once(self) -> None:
        async with self._lock:
            if not self._buffer:
                return
            # Drop the oldest points beyond the per-call cap rather than
            # grow an unbounded second call — a flush tick that's badly
            # behind (stuck task, long AWS outage) should degrade to
            # "some data lost" not "queue grows without bound."
            if len(self._buffer) > _MAX_DATUMS_PER_CALL:
                logger.warning(
                    "Bedrock CloudWatch metrics buffer exceeded %d points; "
                    "dropping %d oldest",
                    _MAX_DATUMS_PER_CALL,
                    len(self._buffer) - _MAX_DATUMS_PER_CALL,
                )
                self._buffer = self._buffer[-_MAX_DATUMS_PER_CALL:]
            batch = self._buffer
            self._buffer = []

        try:
            client = self._cloudwatch_client()
            client.put_metric_data(
                Namespace=NAMESPACE,
                MetricData=[
                    {
                        "MetricName": d.metric_name,
                        "Value": d.value,
                        "Timestamp": d.timestamp,
                        "Dimensions": [
                            {"Name": name, "Value": value} for name, value in d.dimensions
                        ],
                        "Unit": "Count",
                    }
                    for d in batch
                ],
            )
        except Exception as exc:
            # Fail open: never let a CloudWatch outage or misconfiguration
            # affect request handling. The dropped batch is gone (no
            # re-queue — re-queuing indefinitely on a persistent outage
            # would just recreate the unbounded-buffer problem this module
            # exists to avoid), but the next flush tick keeps trying with
            # fresh data.
            logger.warning(
                "Bedrock CloudWatch metrics flush failed (%d data points dropped): %s",
                len(batch),
                exc,
            )

    def _cloudwatch_client(self):  # type: ignore[no-untyped-def]
        if self._client is None:
            import boto3

            session = boto3.Session(profile_name=self._profile, region_name=self._region)
            self._client = session.client("cloudwatch", region_name=self._region)
        return self._client
