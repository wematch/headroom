"""Tests for the Bedrock pilot's CloudWatch metrics emitter.

Covers ``headroom.proxy.bedrock_cloudwatch.BedrockCloudWatchMetrics`` in
isolation — no proxy app, no real AWS calls (the ``cloudwatch`` client is
mocked). What matters for correctness:

1. ``record_request`` only buffers — never calls AWS on the request path.
2. A flush sends buffered data as ``PutMetricData`` under the
   ``HeadroomPilot`` namespace, with a ``CallerIdentity`` dimension per
   request and an ``Error`` datum only when the request errored.
3. The buffer is cleared after a successful flush and preserved (not lost)
   across an unrelated cycle when nothing was recorded.
4. A ``PutMetricData`` failure is swallowed — logged, not raised — so a
   CloudWatch outage never affects request handling.
5. The over-cap truncation drops the OLDEST points, not the newest.
6. ``start()`` is idempotent — calling it twice doesn't launch two flush loops.
"""

from __future__ import annotations

import asyncio

import pytest

from headroom.proxy.bedrock_cloudwatch import (
    _MAX_DATUMS_PER_CALL,
    NAMESPACE,
    BedrockCloudWatchMetrics,
)


class _FakeCloudWatchClient:
    def __init__(self, fail: bool = False):
        self.calls: list[dict] = []
        self._fail = fail

    def put_metric_data(self, **kwargs):
        if self._fail:
            raise RuntimeError("Throttling: Rate exceeded")
        self.calls.append(kwargs)


def _emitter_with_fake_client(fake_client: _FakeCloudWatchClient) -> BedrockCloudWatchMetrics:
    emitter = BedrockCloudWatchMetrics(region="us-west-2")
    emitter._client = fake_client  # type: ignore[attr-defined]
    return emitter


@pytest.mark.asyncio
async def test_record_request_only_buffers_no_aws_call():
    fake = _FakeCloudWatchClient()
    emitter = _emitter_with_fake_client(fake)

    emitter.record_request(caller_identity="DimaS", error=False)

    assert fake.calls == []
    assert len(emitter._buffer) == 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_flush_sends_caller_identity_datum():
    fake = _FakeCloudWatchClient()
    emitter = _emitter_with_fake_client(fake)

    emitter.record_request(caller_identity="DimaS", error=False)
    await emitter._flush_once()

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["Namespace"] == NAMESPACE
    metric_data = call["MetricData"]
    assert len(metric_data) == 1
    datum = metric_data[0]
    assert datum["MetricName"] == "CallerIdentity"
    assert datum["Dimensions"] == [{"Name": "CallerIdentity", "Value": "DimaS"}]


@pytest.mark.asyncio
async def test_flush_sends_error_datum_only_when_errored():
    fake = _FakeCloudWatchClient()
    emitter = _emitter_with_fake_client(fake)

    emitter.record_request(caller_identity="DimaS", error=True)
    await emitter._flush_once()

    metric_names = {d["MetricName"] for d in fake.calls[0]["MetricData"]}
    assert metric_names == {"CallerIdentity", "Error"}


@pytest.mark.asyncio
async def test_flush_omits_error_datum_when_not_errored():
    fake = _FakeCloudWatchClient()
    emitter = _emitter_with_fake_client(fake)

    emitter.record_request(caller_identity="DimaS", error=False)
    await emitter._flush_once()

    metric_names = {d["MetricName"] for d in fake.calls[0]["MetricData"]}
    assert metric_names == {"CallerIdentity"}


@pytest.mark.asyncio
async def test_unattributed_caller_is_a_normal_dimension_value():
    """unattributed is just another CallerIdentity value -> alarmable directly."""
    fake = _FakeCloudWatchClient()
    emitter = _emitter_with_fake_client(fake)

    emitter.record_request(caller_identity="unattributed", error=False)
    await emitter._flush_once()

    datum = fake.calls[0]["MetricData"][0]
    assert datum["Dimensions"] == [{"Name": "CallerIdentity", "Value": "unattributed"}]


@pytest.mark.asyncio
async def test_buffer_cleared_after_successful_flush():
    fake = _FakeCloudWatchClient()
    emitter = _emitter_with_fake_client(fake)

    emitter.record_request(caller_identity="DimaS", error=False)
    await emitter._flush_once()
    await emitter._flush_once()  # second flush with nothing new

    assert len(fake.calls) == 1  # the second flush made no AWS call at all


@pytest.mark.asyncio
async def test_flush_with_empty_buffer_makes_no_aws_call():
    fake = _FakeCloudWatchClient()
    emitter = _emitter_with_fake_client(fake)

    await emitter._flush_once()

    assert fake.calls == []


@pytest.mark.asyncio
async def test_put_metric_data_failure_is_swallowed_not_raised():
    fake = _FakeCloudWatchClient(fail=True)
    emitter = _emitter_with_fake_client(fake)

    emitter.record_request(caller_identity="DimaS", error=False)
    await emitter._flush_once()  # must not raise


@pytest.mark.asyncio
async def test_buffer_dropped_after_failed_flush_not_retried_forever():
    """A failed flush drops that batch — the next flush works with fresh data,
    it doesn't re-queue the failed batch (see module docstring)."""
    fake = _FakeCloudWatchClient(fail=True)
    emitter = _emitter_with_fake_client(fake)

    emitter.record_request(caller_identity="DimaS", error=False)
    await emitter._flush_once()

    assert emitter._buffer == []  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_over_cap_truncation_drops_oldest_points():
    fake = _FakeCloudWatchClient()
    emitter = _emitter_with_fake_client(fake)

    # One caller_identity-only record per call = 1 datum each.
    for i in range(_MAX_DATUMS_PER_CALL + 5):
        emitter.record_request(caller_identity=f"caller-{i}", error=False)

    await emitter._flush_once()

    assert len(fake.calls) == 1
    sent = fake.calls[0]["MetricData"]
    assert len(sent) == _MAX_DATUMS_PER_CALL
    # The oldest 5 (caller-0..caller-4) were dropped; the newest survive.
    sent_callers = {d["Dimensions"][0]["Value"] for d in sent}
    assert "caller-0" not in sent_callers
    assert f"caller-{_MAX_DATUMS_PER_CALL + 4}" in sent_callers


@pytest.mark.asyncio
async def test_start_is_idempotent():
    emitter = BedrockCloudWatchMetrics(region="us-west-2")

    emitter.start(interval_seconds=60.0)
    first_task = emitter._flush_task  # type: ignore[attr-defined]
    emitter.start(interval_seconds=60.0)
    second_task = emitter._flush_task  # type: ignore[attr-defined]

    assert first_task is second_task
    await emitter.stop()


@pytest.mark.asyncio
async def test_stop_cancels_flush_task_and_drains_buffer():
    fake = _FakeCloudWatchClient()
    emitter = _emitter_with_fake_client(fake)
    emitter.start(interval_seconds=60.0)  # long interval so it won't fire on its own

    emitter.record_request(caller_identity="DimaS", error=False)
    await emitter.stop()

    assert emitter._flush_task is None  # type: ignore[attr-defined]
    assert len(fake.calls) == 1  # stop() drained the buffer before returning
