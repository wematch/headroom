"""Tests for the ``GET /inference-profiles`` Bedrock control-plane passthrough.

Claude Code's Bedrock-mode auto-mode classifier calls this route at startup;
without it the proxy 404s and auto mode fails closed (issue #1589). Covers:

1. The route registers ONLY in direct-to-AWS signing mode (``--bedrock-sign``);
   not when unconfigured, and not when a ``--bedrock-api-url`` gateway is set
   instead (that gateway is expected to serve it itself, same as InvokeModel).
2. The request is forwarded to the regional CONTROL-PLANE host
   (``bedrock.<region>.amazonaws.com``), distinct from the ``bedrock-runtime``
   data-plane host InvokeModel uses.
3. The forwarded request carries a fresh SigV4 signature (a GET, no body).
4. Query params (``typeEquals``, ``nextToken``) are preserved.
5. Upstream connection failure returns 502, not a 500.

All forwarding is mocked at ``proxy.http_client`` so no real upstream is needed.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from headroom.proxy.server import ProxyConfig, create_app  # noqa: E402

INFERENCE_PROFILES = "/inference-profiles"


class _FakeUpstream:
    """Minimal stand-in for an httpx streaming response."""

    def __init__(
        self,
        status_code: int = 200,
        headers: dict | None = None,
        chunks: tuple[bytes, ...] = (b'{"inferenceProfileSummaries":[]}',),
    ) -> None:
        self.status_code = status_code
        self.headers = httpx.Headers(headers or {"content-type": "application/json"})
        self._chunks = list(chunks)
        self.closed = False

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


def _install_fake_client(proxy, upstream: _FakeUpstream) -> MagicMock:
    """Replace proxy.http_client so forwarding never touches the network."""
    client = MagicMock()
    client.build_request = MagicMock(return_value=MagicMock(name="upstream_request"))
    client.send = AsyncMock(return_value=upstream)
    client.aclose = AsyncMock()
    proxy.http_client = client
    return client


def _paths(cfg: ProxyConfig) -> set[str]:
    app = create_app(cfg)
    return {r.path for r in app.routes if hasattr(r, "path")}


def _seed_fake_credentials(proxy) -> None:
    """Pre-seed the signer's creds so signing never hits the real AWS chain."""
    Credentials = pytest.importorskip("botocore.credentials").Credentials
    proxy._bedrock_signer()._credentials = Credentials("AKIDEXAMPLE", "secret")


# ── route gating ──────────────────────────────────────────────────────


def test_route_absent_when_bedrock_unconfigured():
    assert INFERENCE_PROFILES not in _paths(ProxyConfig())


def test_route_absent_when_only_gateway_url_set():
    """A --bedrock-api-url gateway is expected to serve this route itself."""
    paths = _paths(ProxyConfig(bedrock_api_url="http://127.0.0.1:4000"))
    assert INFERENCE_PROFILES not in paths


def test_route_present_when_bedrock_sign_set():
    paths = _paths(ProxyConfig(bedrock_sign=True, bedrock_region="us-west-2"))
    assert INFERENCE_PROFILES in paths


# ── forwarding behavior ──────────────────────────────────────────────


def test_forwards_to_control_plane_host_not_runtime_host():
    app = create_app(ProxyConfig(bedrock_sign=True, bedrock_region="us-west-2"))
    with TestClient(app) as client:
        proxy = client.app.state.proxy
        http = _install_fake_client(proxy, _FakeUpstream())
        _seed_fake_credentials(proxy)
        resp = client.get(INFERENCE_PROFILES)

    assert resp.status_code == 200
    call = http.build_request.call_args
    url = call.args[1] if len(call.args) > 1 else call.kwargs["url"]
    assert url.startswith("https://bedrock.us-west-2.amazonaws.com/inference-profiles")
    assert "bedrock-runtime" not in url


def test_request_is_a_signed_get_with_no_body():
    app = create_app(ProxyConfig(bedrock_sign=True, bedrock_region="us-west-2"))
    with TestClient(app) as client:
        proxy = client.app.state.proxy
        http = _install_fake_client(proxy, _FakeUpstream())
        _seed_fake_credentials(proxy)
        resp = client.get(INFERENCE_PROFILES)

    assert resp.status_code == 200
    call = http.build_request.call_args
    method = call.args[0] if call.args else call.kwargs.get("method")
    assert method == "GET"
    assert call.kwargs.get("content") in (b"", None)
    sent_headers = call.kwargs["headers"]
    auth = next((v for k, v in sent_headers.items() if k.lower() == "authorization"), "")
    assert auth.startswith("AWS4-HMAC-SHA256 ")


def test_query_params_preserved():
    app = create_app(ProxyConfig(bedrock_sign=True, bedrock_region="us-west-2"))
    with TestClient(app) as client:
        proxy = client.app.state.proxy
        http = _install_fake_client(proxy, _FakeUpstream())
        _seed_fake_credentials(proxy)
        resp = client.get(INFERENCE_PROFILES, params={"typeEquals": "SYSTEM_DEFINED"})

    assert resp.status_code == 200
    call = http.build_request.call_args
    url = call.args[1] if len(call.args) > 1 else call.kwargs["url"]
    assert "typeEquals=SYSTEM_DEFINED" in url


def test_upstream_connect_error_returns_502():
    app = create_app(ProxyConfig(bedrock_sign=True, bedrock_region="us-west-2"))
    with TestClient(app) as client:
        proxy = client.app.state.proxy
        client_mock = MagicMock()
        client_mock.build_request = MagicMock(return_value=MagicMock(name="upstream_request"))
        client_mock.send = AsyncMock(side_effect=httpx.ConnectError("boom"))
        client_mock.aclose = AsyncMock()
        proxy.http_client = client_mock
        _seed_fake_credentials(proxy)
        resp = client.get(INFERENCE_PROFILES)

    assert resp.status_code == 502
