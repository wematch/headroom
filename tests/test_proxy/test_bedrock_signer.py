"""Tests for the AWS SigV4 re-signer used by the Bedrock direct-to-AWS path.

These cover ``headroom.proxy.bedrock_signer.BedrockSigner`` in isolation — no
proxy app, no ``headroom._core``. botocore is the only dependency, and it is a
hard dep of the package.

What matters for correctness:

1. The endpoint host is the regional Bedrock runtime host.
2. The signature is computed over the *exact body bytes* we pass — change the
   body, get a different signature (this is the whole point: we re-sign after
   compression mutates the body).
3. Stale signing headers (Authorization, X-Amz-Date, the old Host) are replaced,
   not carried forward.
4. Non-auth passthrough headers (content-type, anthropic-beta, Bedrock guardrail
   headers) survive into the signed set.
5. Missing credentials raise a clear error rather than forwarding unsigned.
"""

from __future__ import annotations

import pytest

botocore = pytest.importorskip("botocore")

from botocore.credentials import Credentials  # noqa: E402

from headroom.proxy.bedrock_signer import BedrockSigner, BedrockSigningError  # noqa: E402

_FAKE_CREDS = Credentials(access_key="AKIDEXAMPLE", secret_key="secret", token="sess-token")
_REGION = "us-west-2"
_URL = (
    f"https://bedrock-runtime.{_REGION}.amazonaws.com"
    "/model/us.anthropic.claude-opus-4-8-v1%3A0/invoke"
)


def _signer(creds: Credentials | None = _FAKE_CREDS) -> BedrockSigner:
    s = BedrockSigner(region=_REGION)
    # Inject creds so we never touch the real AWS credential chain in unit tests.
    s._credentials = creds  # type: ignore[attr-defined]
    return s


def test_endpoint_base_is_regional_host():
    assert (
        BedrockSigner(region="eu-central-1").endpoint_base()
        == "https://bedrock-runtime.eu-central-1.amazonaws.com"
    )


def test_sign_sets_sigv4_authorization_and_host():
    headers = _signer().sign(
        url=_URL,
        body=b'{"messages":[],"max_tokens":8}',
        inbound_headers={"content-type": "application/json"},
    )
    auth = headers.get("Authorization", "")
    assert auth.startswith("AWS4-HMAC-SHA256 ")
    assert f"/{_REGION}/bedrock/aws4_request" in auth
    assert "X-Amz-Date" in headers
    assert "X-Amz-Security-Token" in headers  # session token threaded through
    assert headers["host"] == f"bedrock-runtime.{_REGION}.amazonaws.com"


def test_signature_covers_body_bytes():
    """Different body → different signature. This is why we sign AFTER compression."""
    sign = _signer().sign
    a = sign(url=_URL, body=b'{"a":1}', inbound_headers={"content-type": "application/json"})
    b = sign(url=_URL, body=b'{"a":2}', inbound_headers={"content-type": "application/json"})
    assert a["Authorization"] != b["Authorization"]


def test_stale_signing_headers_are_dropped_not_reused():
    """The inbound request carried a SigV4 signature over the OLD body; it must
    not leak into the re-signed set."""
    headers = _signer().sign(
        url=_URL,
        body=b'{"messages":[]}',
        inbound_headers={
            "content-type": "application/json",
            "Authorization": "AWS4-HMAC-SHA256 Credential=STALE/old/bedrock/aws4_request",
            "X-Amz-Date": "20200101T000000Z",
            "host": "bedrock-runtime.us-east-1.amazonaws.com",  # wrong region!
        },
    )
    # Re-signed, not the stale value.
    assert "STALE" not in headers["Authorization"]
    assert headers["X-Amz-Date"] != "20200101T000000Z"
    # Host points at the URL we actually forward to.
    assert headers["host"] == f"bedrock-runtime.{_REGION}.amazonaws.com"


def test_passthrough_headers_survive():
    """Guardrail + anthropic beta headers must reach Bedrock (and be signed)."""
    headers = _signer().sign(
        url=_URL,
        body=b"{}",
        inbound_headers={
            "content-type": "application/json",
            "anthropic-beta": "context-1m-2025-08-07",
            "x-amzn-bedrock-guardrailidentifier": "gr-123",
        },
    )
    assert headers["anthropic-beta"] == "context-1m-2025-08-07"
    assert headers["x-amzn-bedrock-guardrailidentifier"] == "gr-123"


def test_signed_headers_list_includes_passthrough():
    """A passthrough header that SigV4 signs must appear in SignedHeaders, or AWS
    rejects the request. Guards against signing a header set that omits it."""
    headers = _signer().sign(
        url=_URL,
        body=b"{}",
        inbound_headers={
            "content-type": "application/json",
            "anthropic-beta": "context-1m-2025-08-07",
        },
    )
    auth = headers["Authorization"]
    signed = auth.split("SignedHeaders=", 1)[1].split(",", 1)[0]
    assert "anthropic-beta" in signed
    assert "host" in signed


def test_missing_credentials_raises():
    s = BedrockSigner(region=_REGION)
    # Force the boto3 chain to yield nothing.
    import boto3

    class _NoCredSession:
        def __init__(self, *a, **k):
            pass

        def get_credentials(self):
            return None

    orig = boto3.Session
    boto3.Session = _NoCredSession  # type: ignore[assignment]
    try:
        with pytest.raises(BedrockSigningError):
            s.sign(url=_URL, body=b"{}", inbound_headers={})
    finally:
        boto3.Session = orig  # type: ignore[assignment]


# ── per-caller attribution (sts:AssumeRole + SourceIdentity) ────────────
#
# When `bedrock_attribution_role_arn` is configured, the signer resolves a
# caller from the x-headroom-caller header and signs with per-caller
# temporary credentials from sts:AssumeRole (RoleSessionName/SourceIdentity =
# caller) instead of the base credential chain — so AWS's own Bedrock
# invocation log records assumed-role/<role>/<caller> per request, keeping
# existing per-developer cost attribution working for proxied traffic. See
# the module docstring and the pilot spec (§2 point 3, §4 step 2.5).


class _FakeStsClient:
    """Stand-in for boto3's sts client — records calls, returns fixed creds."""

    def __init__(self, expires_in_seconds: float = 3600.0, fail: bool = False):
        self.calls: list[dict] = []
        self._expires_in = expires_in_seconds
        self._fail = fail

    def assume_role(self, **kwargs):
        self.calls.append(kwargs)
        if self._fail:
            raise RuntimeError("AccessDenied: not authorized to assume this role")
        from datetime import datetime, timedelta, timezone

        return {
            "Credentials": {
                "AccessKeyId": f"AKIA-{kwargs['RoleSessionName']}",
                "SecretAccessKey": "secret",
                "SessionToken": "sess-token",
                "Expiration": datetime.now(timezone.utc) + timedelta(seconds=self._expires_in),
            }
        }


def _attributed_signer(
    sts_client: _FakeStsClient,
    role_arn: str = "arn:aws:iam::123:role/headroom-proxy-attribution",
) -> BedrockSigner:
    """A signer configured for attribution, with boto3.Session mocked to
    return sts_client and no-op for the base (non-attributed) credential path."""
    s = BedrockSigner(region=_REGION, attribution_role_arn=role_arn)

    import boto3

    class _FakeSession:
        def __init__(self, *a, **k):
            pass

        def client(self, service, region_name=None):
            assert service == "sts"
            return sts_client

        def get_credentials(self):
            return _FAKE_CREDS  # base chain, used for the unattributed fallback

    boto3.Session = _FakeSession  # type: ignore[assignment]
    return s


@pytest.mark.parametrize(
    "headers,expected",
    [
        ({"x-headroom-caller": "DimaS"}, "DimaS"),
        ({"X-Headroom-Caller": "DimaS"}, "DimaS"),  # case-insensitive header name
        ({}, None),
        ({"x-headroom-caller": ""}, None),
        ({"x-headroom-caller": "   "}, None),
        ({"x-headroom-caller": "Dima S"}, "Dima-S"),  # space sanitized
        ({"x-headroom-caller": "wimi/agent\\role"}, "wimi-agent-role"),
        ({"x-headroom-caller": "@"}, None),  # sanitizes to < 2 chars
        ({"x-headroom-caller": "a" * 100}, "a" * 64),  # truncated to 64
    ],
)
def test_resolve_caller(headers, expected):
    assert BedrockSigner.resolve_caller(headers) == expected


def test_sign_for_caller_uses_assume_role_with_source_identity():
    sts = _FakeStsClient()
    s = _attributed_signer(sts)

    headers, attributed = s.sign_for_caller(
        url=_URL, body=b"{}", inbound_headers={"content-type": "application/json"}, caller="DimaS"
    )

    assert attributed == "DimaS"
    assert len(sts.calls) == 1
    assert sts.calls[0]["RoleArn"] == "arn:aws:iam::123:role/headroom-proxy-attribution"
    assert sts.calls[0]["RoleSessionName"] == "DimaS"
    assert sts.calls[0]["SourceIdentity"] == "DimaS"
    # Signed with the per-caller creds (access key embeds the caller name in our fake).
    assert "AKIA-DimaS" in headers["Authorization"]


def test_sign_for_caller_caches_credentials_across_calls():
    sts = _FakeStsClient()
    s = _attributed_signer(sts)

    s.sign_for_caller(url=_URL, body=b"{}", inbound_headers={}, caller="DimaS")
    s.sign_for_caller(url=_URL, body=b"{}", inbound_headers={}, caller="DimaS")
    s.sign_for_caller(url=_URL, body=b"{}", inbound_headers={}, caller="DimaS")

    assert len(sts.calls) == 1  # only the first call hit STS


def test_sign_for_caller_re_assumes_near_expiry():
    sts = _FakeStsClient(expires_in_seconds=60.0)  # inside the refresh margin
    s = _attributed_signer(sts)

    s.sign_for_caller(url=_URL, body=b"{}", inbound_headers={}, caller="DimaS")
    s.sign_for_caller(url=_URL, body=b"{}", inbound_headers={}, caller="DimaS")

    assert len(sts.calls) == 2  # near-expiry credential wasn't reused


def test_sign_for_caller_separate_cache_per_caller():
    sts = _FakeStsClient()
    s = _attributed_signer(sts)

    s.sign_for_caller(url=_URL, body=b"{}", inbound_headers={}, caller="DimaS")
    s.sign_for_caller(url=_URL, body=b"{}", inbound_headers={}, caller="NicolasGuerineau")
    s.sign_for_caller(url=_URL, body=b"{}", inbound_headers={}, caller="DimaS")  # cached

    assert len(sts.calls) == 2
    assert {c["RoleSessionName"] for c in sts.calls} == {"DimaS", "NicolasGuerineau"}


def test_sign_for_caller_falls_back_to_base_creds_when_caller_is_none():
    """No x-headroom-caller header resolved -> unattributed, base credential chain."""
    sts = _FakeStsClient()
    s = _attributed_signer(sts)

    headers, attributed = s.sign_for_caller(
        url=_URL, body=b"{}", inbound_headers={"content-type": "application/json"}, caller=None
    )

    assert attributed == "unattributed"
    assert sts.calls == []
    auth = headers["Authorization"]
    assert "AKIDEXAMPLE" in auth  # base chain's fake access key


def test_sign_for_caller_falls_back_to_base_creds_when_assume_role_fails():
    """AssumeRole denied/throttled -> fail open to base creds, never block the request."""
    sts = _FakeStsClient(fail=True)
    s = _attributed_signer(sts)

    headers, attributed = s.sign_for_caller(
        url=_URL, body=b"{}", inbound_headers={"content-type": "application/json"}, caller="DimaS"
    )

    assert attributed == "unattributed"
    assert "AKIDEXAMPLE" in headers["Authorization"]


def test_sign_for_caller_without_attribution_configured_is_always_unattributed():
    """No attribution_role_arn set -> base creds regardless of a resolved caller."""
    s = BedrockSigner(region=_REGION)
    s._credentials = _FAKE_CREDS  # type: ignore[attr-defined]

    headers, attributed = s.sign_for_caller(
        url=_URL, body=b"{}", inbound_headers={"content-type": "application/json"}, caller="DimaS"
    )

    assert attributed == "unattributed"
    assert not s.attribution_enabled
