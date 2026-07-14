"""AWS Bedrock ``InvokeModel`` passthrough handler for HeadroomProxy.

Claude Code (and other clients) launched with ``CLAUDE_CODE_USE_BEDROCK=1``
talk to a Bedrock *runtime endpoint* over plain HTTP, POSTing to
``/model/{modelId}/invoke`` and ``/model/{modelId}/invoke-with-response-stream``
instead of the Anthropic ``/v1/messages`` route. Those requests previously fell
through Headroom's catch-all and were forwarded verbatim — no compression.

This mixin intercepts that Bedrock REST shape, compresses the request body with
the **same** ``anthropic_pipeline`` used for ``/v1/messages``, and forwards to a
configurable upstream (``config.bedrock_api_url``). The InvokeModel body for
Anthropic models *is* the Anthropic Messages shape
(``{anthropic_version, system, messages, max_tokens, …}``; the model travels in
the URL), so the existing pipeline applies with no translation.

SigV4. Rewriting the body invalidates the caller's SigV4 signature (the
signature covers a hash of the body). There are two ways to forward safely:

* ``--bedrock-api-url`` / ``BEDROCK_TARGET_API_URL`` — forward to a gateway that
  re-signs or does not verify the inbound signature (LiteLLM, LocalStack, a
  corporate Bedrock proxy). Forwarded verbatim; Headroom does not re-sign.
* ``--bedrock-sign`` / ``HEADROOM_BEDROCK_SIGN`` — re-sign the compressed body
  with SigV4 and forward **direct to the regional AWS endpoint**. This is what
  powers ``headroom wrap claude`` under ``CLAUDE_CODE_USE_BEDROCK=1`` with no
  gateway. See ``headroom/proxy/bedrock_signer.py``.

The routes register when **either** is configured. ``bedrock_api_url`` takes
precedence when both are set (an explicit gateway is forwarded to verbatim).

The response is forwarded byte-faithfully: the non-streaming reply is Anthropic
JSON and the streaming reply uses AWS event-stream binary framing — neither is
parsed or mutated, since all compression happens request-side.
"""

from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    from fastapi import Request
    from fastapi.responses import Response, StreamingResponse

logger = logging.getLogger("headroom.proxy")

LOG_TAG = "bedrock_invoke"


class BedrockHandlerMixin:
    """Mixin providing the Bedrock InvokeModel passthrough handler."""

    def _bedrock_signing_enabled(self) -> bool:
        """True when we re-sign direct-to-AWS (no gateway configured)."""
        # An explicit gateway wins: forward to it verbatim, never re-sign.
        if getattr(self.config, "bedrock_api_url", None):  # type: ignore[attr-defined]
            return False
        return bool(getattr(self.config, "bedrock_sign", False))  # type: ignore[attr-defined]

    def _bedrock_signer(self):  # type: ignore[no-untyped-def]
        """Lazily build (and cache) the SigV4 signer for direct-to-AWS mode."""
        signer = getattr(self, "_cached_bedrock_signer", None)
        if signer is None:
            from headroom.proxy.bedrock_signer import BedrockSigner

            signer = BedrockSigner(
                region=getattr(self.config, "bedrock_region", "us-west-2"),  # type: ignore[attr-defined]
                profile=getattr(self.config, "bedrock_profile", None),  # type: ignore[attr-defined]
                attribution_role_arn=getattr(  # type: ignore[attr-defined]
                    self.config, "bedrock_attribution_role_arn", None
                ),
            )
            self._cached_bedrock_signer = signer
        return signer

    def _bedrock_caller_map(self):  # type: ignore[no-untyped-def]
        """Lazily build and start the CloudTrail-based caller map (if signing enabled)."""
        if not self._bedrock_signing_enabled():
            return None
        cm = getattr(self, "_cached_bedrock_caller_map", None)
        if cm is None:
            from headroom.proxy.cloudtrail_caller_map import CloudTrailCallerMap

            cm = CloudTrailCallerMap(
                region=getattr(self.config, "bedrock_region", "us-east-1"),  # type: ignore[attr-defined]
                profile=getattr(self.config, "bedrock_profile", None),  # type: ignore[attr-defined]
            )
            cm.start()
            self._cached_bedrock_caller_map = cm
        return cm

    def _bedrock_cloudwatch_metrics(self):  # type: ignore[no-untyped-def]
        """Lazily build, cache, and start the pilot's CloudWatch metrics emitter.

        Returns ``None`` when ``bedrock_cloudwatch_metrics`` isn't configured
        — callers must handle that, there's no metrics-disabled no-op
        instance. ``start()`` is idempotent (see
        ``BedrockCloudWatchMetrics.start``), so calling this on every request
        is cheap after the first call actually launches the flush task.
        """
        if not getattr(self.config, "bedrock_cloudwatch_metrics", False):  # type: ignore[attr-defined]
            return None
        emitter = getattr(self, "_cached_bedrock_cloudwatch_metrics", None)
        if emitter is None:
            from headroom.proxy.bedrock_cloudwatch import BedrockCloudWatchMetrics

            emitter = BedrockCloudWatchMetrics(
                region=getattr(self.config, "bedrock_region", "us-west-2"),  # type: ignore[attr-defined]
                profile=getattr(self.config, "bedrock_profile", None),  # type: ignore[attr-defined]
            )
            self._cached_bedrock_cloudwatch_metrics = emitter
        emitter.start()
        return emitter

    def _bedrock_upstream_base(self) -> str | None:
        """Resolved Bedrock upstream, or ``None`` when unconfigured.

        Precedence: an explicit ``config.bedrock_api_url`` (a re-signing
        gateway) wins; otherwise, when ``config.bedrock_sign`` is set, the
        regional AWS Bedrock runtime endpoint derived from the configured
        region. ``None`` means the feature is off — the routes are not even
        registered in that case, so a ``None`` here is a defensive guard only.
        """
        base = getattr(self.config, "bedrock_api_url", None)  # type: ignore[attr-defined]
        if base:
            return base.rstrip("/")
        if getattr(self.config, "bedrock_sign", False):  # type: ignore[attr-defined]
            return self._bedrock_signer().endpoint_base()
        return None

    def _sign_if_needed(
        self,
        signing: bool,
        *,
        url: str,
        body: bytes,
        inbound_headers: dict[str, str],
        caller: str | None = None,
    ) -> tuple[dict[str, str], str | None]:
        """Return (outbound headers, attributed caller) for direct-to-AWS mode.

        In gateway mode (``signing`` is False) the inbound headers pass through
        unchanged — the gateway owns signing, and there's no attribution to
        report (``None``). In direct-to-AWS mode the headers carry a fresh
        signature computed over ``body`` (the exact bytes about to be
        forwarded). When per-caller attribution is configured (see
        ``BedrockSigner.sign_for_caller``), ``caller`` (pre-resolved from the
        inbound ``x-headroom-caller`` header, since it won't survive header
        stripping) determines which identity signs; the second element of the
        return value reports what actually happened (``caller``,
        ``"unattributed"``, or ``None`` outside signing mode) for the
        ``CallerIdentity`` metrics dimension.
        """
        if not signing:
            return inbound_headers, None
        signer = self._bedrock_signer()
        return signer.sign_for_caller(
            url=url, body=body, inbound_headers=inbound_headers, caller=caller
        )

    async def handle_bedrock_invoke(
        self,
        request: Request,
        model_id: str,
        *,
        stream: bool,
    ) -> Response | StreamingResponse:
        """Compress and forward a Bedrock ``InvokeModel`` request.

        Args:
            request: The inbound FastAPI request.
            model_id: The Bedrock model / inference-profile id captured from the
                URL path (may contain ``.``, ``:`` and ``/``).
            stream: ``True`` for ``invoke-with-response-stream``.
        """
        from fastapi.responses import JSONResponse, Response

        from headroom.proxy.auth_mode import classify_client
        from headroom.proxy.helpers import (
            COMPRESSION_TIMEOUT_SECONDS,
            MAX_MESSAGE_ARRAY_LENGTH,
            _headroom_bypass_enabled,
            _strip_internal_headers,
            extract_tags,
            read_request_json_with_bytes,
        )
        from headroom.proxy.modes import is_cache_mode
        from headroom.utils import extract_user_query

        start_time = time.time()
        request_id = await self._next_request_id()  # type: ignore[attr-defined]

        base = self._bedrock_upstream_base()
        if base is None:
            # Routes only register when configured, so this is unreachable in
            # practice; fail loud rather than silently forwarding nowhere.
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "type": "configuration_error",
                        "message": (
                            "Bedrock passthrough requested but neither "
                            "--bedrock-api-url nor --bedrock-sign is set."
                        ),
                    }
                },
            )

        suffix = "invoke-with-response-stream" if stream else "invoke"
        url = f"{base}/model/{quote(model_id, safe='')}/{suffix}"
        if request.url.query:
            url = f"{url}?{request.url.query}"

        # Outbound headers (case-insensitive drops). Two header sets:
        #   - verbatim: forwards the original bytes, so the inbound
        #     content-length / content-encoding still describe the body.
        #   - rewritten: the body we forward is decompressed JSON (possibly
        #     compressed by the pipeline), so content-length must be recomputed
        #     by httpx and the stale content-encoding dropped. Keeping the
        #     inbound content-length here is the classic "Too little data for
        #     declared Content-Length" footgun once the body shrinks.
        # In gateway mode we never touch the auth headers — the upstream gateway
        # owns (re-)signing. In direct-to-AWS signing mode we strip the stale
        # signature and recompute it over the bytes we actually forward (see
        # ``_sign_if_needed``).
        signing = self._bedrock_signing_enabled()
        raw_headers = dict(request.headers.items())
        in_headers = _strip_internal_headers(raw_headers)
        client = classify_client(raw_headers)
        tags = extract_tags(raw_headers)
        # Resolved from raw_headers (BEFORE stripping) — CALLER_HEADER is one
        # of the x-headroom-* keys _strip_internal_headers removes, so it
        # would otherwise be gone by the time signing needs it.
        from headroom.proxy.bedrock_signer import BedrockSigner

        caller = BedrockSigner.resolve_caller(raw_headers, self._bedrock_caller_map())
        verbatim_drop = {"host", "accept-encoding"}
        rewritten_drop = verbatim_drop | {"content-length", "content-encoding"}
        verbatim_headers = {k: v for k, v in in_headers.items() if k.lower() not in verbatim_drop}
        out_headers = {k: v for k, v in in_headers.items() if k.lower() not in rewritten_drop}

        # Read the body up front so we can fail open to a verbatim forward on any
        # parse error (a malformed body is the gateway's problem, not ours).
        try:
            body, raw = await read_request_json_with_bytes(request)
        except Exception as err:
            from starlette.requests import ClientDisconnect

            if isinstance(err, ClientDisconnect):
                logger.debug("[%s] %s client disconnected during body read", request_id, LOG_TAG)
                return Response(status_code=204)
            logger.warning(
                "[%s] %s could not parse body; forwarding verbatim: %s",
                request_id,
                LOG_TAG,
                err,
            )
            raw_only = await request.body()
            # Even verbatim bytes must be re-signed in direct-to-AWS mode: we
            # changed the Host to the regional endpoint, so the inbound
            # signature no longer matches regardless of the body.
            fwd_headers, attributed_caller = self._sign_if_needed(
                signing, url=url, body=raw_only, inbound_headers=verbatim_headers, caller=caller
            )
            response = await self._forward_bedrock(
                url=url,
                headers=fwd_headers,
                content=raw_only,
                stream=stream,
                request_id=request_id,
            )
            cw_metrics = self._bedrock_cloudwatch_metrics()
            if cw_metrics is not None and attributed_caller is not None:
                cw_metrics.record_request(
                    caller_identity=attributed_caller, error=response.status_code >= 400
                )
            return response

        messages = body.get("messages")
        bypass = (
            _headroom_bypass_enabled(request.headers)
            or not getattr(self.config, "optimize", True)  # type: ignore[attr-defined]
            or is_cache_mode(getattr(self.config, "mode", "token"))  # type: ignore[attr-defined]
            or not isinstance(messages, list)
            or not messages
            or len(messages) > MAX_MESSAGE_ARRAY_LENGTH
        )

        outbound = raw
        original_tokens = 0
        optimized_tokens = 0
        tokens_saved = 0
        transforms_applied: tuple[str, ...] = ()
        pipeline_timing: dict[str, float] | None = None

        if not bypass:
            try:
                context_limit = self.anthropic_provider.get_context_limit(model_id)  # type: ignore[attr-defined]
                result = await self._run_compression_in_executor(  # type: ignore[attr-defined]
                    lambda: self.anthropic_pipeline.apply(  # type: ignore[attr-defined]
                        messages=messages,
                        model=model_id,
                        model_limit=context_limit,
                        context=extract_user_query(messages),
                        request_id=request_id,
                    ),
                    timeout=COMPRESSION_TIMEOUT_SECONDS,
                )
                if result.messages != messages:
                    body["messages"] = result.messages
                    outbound = json.dumps(body).encode("utf-8")
                    original_tokens = result.tokens_before
                    optimized_tokens = result.tokens_after
                    tokens_saved = max(0, result.tokens_before - result.tokens_after)
                    transforms_applied = tuple(result.transforms_applied)
                    pipeline_timing = result.timing
                    logger.info(
                        "[%s] %s compressed %d→%d tokens (%d saved) model=%s",
                        request_id,
                        LOG_TAG,
                        result.tokens_before,
                        result.tokens_after,
                        tokens_saved,
                        model_id,
                    )
            except Exception as err:
                # Fail open: never break a request because compression failed.
                logger.warning(
                    "[%s] %s compression failed; forwarding verbatim: %s",
                    request_id,
                    LOG_TAG,
                    err,
                )
                outbound = raw

        out_headers["content-type"] = "application/json"
        # Sign LAST: the signature must hash exactly the bytes we forward
        # (``outbound``), after compression has finalized them.
        fwd_headers, attributed_caller = self._sign_if_needed(
            signing, url=url, body=outbound, inbound_headers=out_headers, caller=caller
        )
        response = await self._forward_bedrock(
            url=url,
            headers=fwd_headers,
            content=outbound,
            stream=stream,
            request_id=request_id,
        )

        # Best-effort metrics. Output tokens are left at 0 (the RequestOutcome
        # contract treats 0 as "not measured") — Bedrock responses are forwarded
        # byte-faithfully and never parsed. The valuable figure, request-side
        # compression, is recorded in full.
        try:
            from headroom.proxy.outcome import RequestOutcome

            if attributed_caller is not None:
                # CallerIdentity metrics dimension for the pilot's own
                # HeadroomPilot-side observability (cross-check only — AWS's
                # Bedrock invocation log, via the assumed-role identity, is
                # the source of truth for per-developer cost attribution).
                tags = {**tags, "caller_identity": attributed_caller}

            await self._record_request_outcome(  # type: ignore[attr-defined]
                RequestOutcome(
                    request_id=request_id,
                    provider="bedrock",
                    model=model_id,
                    original_tokens=original_tokens,
                    optimized_tokens=optimized_tokens,
                    output_tokens=0,
                    tokens_saved=tokens_saved,
                    attempted_input_tokens=original_tokens,
                    total_latency_ms=(time.time() - start_time) * 1000,
                    transforms_applied=transforms_applied,
                    pipeline_timing=pipeline_timing,
                    tags=tags,
                    client=client,
                    username=attributed_caller,
                )
            )
        except Exception:
            logger.debug("[%s] %s outcome recording failed", request_id, LOG_TAG, exc_info=True)

        cw_metrics = self._bedrock_cloudwatch_metrics()
        if cw_metrics is not None and attributed_caller is not None:
            cw_metrics.record_request(
                caller_identity=attributed_caller, error=response.status_code >= 400
            )

        return response

    async def handle_bedrock_list_inference_profiles(
        self,
        request: Request,
    ) -> Response:
        """Proxy ``GET /inference-profiles`` to the Bedrock control plane.

        Claude Code's Bedrock-mode auto-mode classifier calls this at startup
        to resolve inference-profile IDs; the proxy previously 404d it since
        only the data-plane InvokeModel routes were implemented (issue
        #1589). No compression applies here — there is no message body, just
        a small metadata listing — so this is a straight re-signed
        passthrough to the regional control-plane host
        (``bedrock.<region>.amazonaws.com``, distinct from the
        ``bedrock-runtime`` host InvokeModel uses).

        Only registered when Bedrock direct-to-AWS signing is configured
        (``--bedrock-sign``); when an explicit ``--bedrock-api-url`` gateway
        is set instead, that gateway is expected to serve this route itself,
        same as the InvokeModel routes.
        """
        from fastapi.responses import JSONResponse

        from headroom.proxy.helpers import _strip_internal_headers

        request_id = await self._next_request_id()  # type: ignore[attr-defined]

        if not self._bedrock_signing_enabled():
            # Routes only register in signing mode (see register_provider_routes),
            # so this is unreachable in practice; fail loud rather than silently
            # forwarding nowhere.
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "type": "configuration_error",
                        "message": "Bedrock inference-profiles passthrough requires --bedrock-sign.",
                    }
                },
            )

        signer = self._bedrock_signer()
        url = f"{signer.control_plane_endpoint_base()}/inference-profiles"
        if request.url.query:
            url = f"{url}?{request.url.query}"

        raw_headers = dict(request.headers.items())
        caller = signer.resolve_caller(raw_headers, self._bedrock_caller_map())
        in_headers = _strip_internal_headers(raw_headers)
        drop = {"host", "accept-encoding", "content-length", "content-encoding"}
        inbound_headers = {k: v for k, v in in_headers.items() if k.lower() not in drop}
        fwd_headers, attributed_caller = signer.sign_for_caller(
            url=url, inbound_headers=inbound_headers, method="GET", caller=caller
        )

        response = await self._forward_bedrock(  # type: ignore[return-value]
            url=url,
            headers=fwd_headers,
            stream=False,
            request_id=request_id,
            method="GET",
        )
        cw_metrics = self._bedrock_cloudwatch_metrics()
        if cw_metrics is not None:
            cw_metrics.record_request(
                caller_identity=attributed_caller, error=response.status_code >= 400
            )
        return response

    async def _forward_bedrock(
        self,
        *,
        url: str,
        headers: dict[str, str],
        content: bytes = b"",
        stream: bool,
        request_id: str,
        method: str = "POST",
    ) -> Response | StreamingResponse:
        """Stream a request to the Bedrock upstream, byte-faithfully.

        Uses the canonical httpx-as-reverse-proxy pattern: open the upstream
        with ``stream=True`` so status + headers are available immediately, then
        hand the raw byte iterator to ``StreamingResponse`` and close the
        upstream connection via a background task. Works for both the JSON
        ``invoke`` reply and the event-stream ``invoke-with-response-stream``
        reply — neither is buffered or mutated. ``method``/body-less calls
        (e.g. ``GET /inference-profiles``, issue #1589) reuse the same path.
        """
        import httpx
        from fastapi.responses import JSONResponse, StreamingResponse
        from starlette.background import BackgroundTask

        assert self.http_client is not None  # type: ignore[attr-defined]
        upstream_request = self.http_client.build_request(  # type: ignore[attr-defined]
            method,
            url,
            headers=headers,
            content=content,
        )
        try:
            upstream = await self.http_client.send(upstream_request, stream=True)  # type: ignore[attr-defined]
        except (httpx.ConnectError, httpx.TimeoutException) as err:
            logger.warning("[%s] %s upstream connect failed: %s", request_id, LOG_TAG, err)
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "type": "connection_error",
                        "message": f"Failed to connect to Bedrock upstream: {err}",
                    }
                },
            )

        # Forward raw (still-encoded) bytes, so strip hop-by-hop headers that
        # would conflict with StreamingResponse's own framing. content-encoding
        # and content-type are preserved.
        resp_headers = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower() not in ("content-length", "transfer-encoding", "connection")
        }
        media_type = upstream.headers.get("content-type")
        return StreamingResponse(
            upstream.aiter_raw(),
            status_code=upstream.status_code,
            headers=resp_headers,
            media_type=media_type,
            background=BackgroundTask(upstream.aclose),
        )
