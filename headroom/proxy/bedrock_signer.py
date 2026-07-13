"""AWS SigV4 re-signing for the Bedrock ``InvokeModel`` passthrough.

Claude Code (and the AWS SDK/CLI) sign every Bedrock runtime request with
SigV4 — and the signature covers a SHA-256 hash of the request body. Headroom's
Bedrock handler rewrites that body to compress it, which invalidates the
caller's signature: forwarding it to raw AWS then fails with a 403
``InvalidSignatureException``.

This module re-signs the *post-compression* body so the bytes AWS receives are
the bytes that were signed. It is the Python analogue of the Rust proxy's
native SigV4 surface (``docs/bedrock.md``), and it lets ``headroom wrap claude``
support ``CLAUDE_CODE_USE_BEDROCK=1`` direct-to-AWS — no re-signing gateway
(LiteLLM / LocalStack) required.

Credentials are resolved once, lazily, via the standard ``boto3`` credential
chain (env vars, shared config/credentials profile, SSO cache, IMDS, ECS/EKS
role). The chain is the same one ``aws`` and Claude Code already use, so if
Claude Code can reach Bedrock without Headroom, the signer can too.

Per-caller attribution (``bedrock_attribution_role_arn``). When every proxied
request signs with the same base credentials, AWS's own Bedrock invocation log
(``/aws/bedrock/model-invocations``) records the *proxy's* identity for every
call — collapsing per-developer cost attribution that existing tooling reads
from that same log. When an attribution role ARN is configured, the signer
instead resolves a caller identity per request (from the ``x-headroom-caller``
header) and calls ``sts:AssumeRole`` on that role with ``RoleSessionName`` /
``SourceIdentity`` set to the caller — so AWS records
``assumed-role/<role>/<caller>`` instead. Temporary credentials are cached per
caller (AWS's default 1h session, refreshed with headroom before it expires)
so this costs one STS round-trip per caller per session, not per request. A
caller that can't be resolved (header absent, or the AssumeRole call itself
fails) falls back to signing with the base credential chain — the request is
never blocked or forwarded unsigned; it's just attributed less precisely.
"""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from botocore.credentials import Credentials
    from headroom.proxy.cloudtrail_caller_map import CloudTrailCallerMap

logger = logging.getLogger("headroom.proxy")

# Bedrock runtime signs under this service name.
_SERVICE = "bedrock"

# Headers that must never be copied from the inbound request into the set we
# re-sign: the host changes (we forward to the regional Bedrock endpoint), the
# old signature/date are stale, and content-length/encoding describe the
# pre-compression body. SigV4 recomputes the ones it needs.
#
# x-forwarded-for/proto/port are hop-by-hop: headroom itself sits behind an
# ALB that stamps them onto the inbound request, and AWS's own front door for
# bedrock-runtime mutates/appends to x-forwarded-for again before the request
# is actually received. Signing them bakes in a value that no longer matches
# by the time AWS computes its canonical request, producing a 403
# "signature we calculated does not match" even though credentials are fine.
_DROP_FOR_SIGNING = frozenset(
    {
        "host",
        "authorization",
        "x-amz-date",
        "x-amz-security-token",
        "x-amz-content-sha256",
        "content-length",
        "content-encoding",
        "accept-encoding",
        "connection",
        "x-forwarded-for",
        "x-forwarded-proto",
        "x-forwarded-port",
    }
)

# The header pilot volunteers set via ANTHROPIC_CUSTOM_HEADERS to declare who
# they are for cost-attribution purposes (see the pilot spec, §4 step 2.5).
# Cost-attribution signal only — never an authorization input. Spoofable by
# anything that can reach the proxy inside its network trust boundary, which
# is the same trust level the proxy already extends to the request itself.
CALLER_HEADER = "x-headroom-caller"

# RoleSessionName / SourceIdentity constraints (IAM API limits):
# 2-64 chars, [\w+=,.@-] only.
_SESSION_NAME_RE = re.compile(r"^[\w+=,.@-]{2,64}$")

# Refresh the cached per-caller credentials this long before they actually
# expire, so a request never races a credential that's a few seconds from
# expiring. AssumeRole's default session duration is 1h; refreshing at the
# 55-minute mark keeps a comfortable margin without re-assuming on every
# request for high-frequency callers.
_CALLER_CREDENTIAL_REFRESH_MARGIN_SECONDS = 5 * 60


class BedrockSigningError(RuntimeError):
    """Raised when credentials cannot be resolved or signing fails."""


class BedrockSigner:
    """Re-signs Bedrock InvokeModel requests with SigV4 after compression.

    One instance per proxy process. Credentials are resolved on first use and
    cached; ``botocore``'s credential objects refresh themselves for the
    refreshable sources (SSO, assume-role, IMDS), so a long-lived proxy keeps
    working across credential rotation without re-resolving.
    """

    def __init__(
        self,
        region: str,
        profile: str | None = None,
        attribution_role_arn: str | None = None,
    ) -> None:
        self._region = region
        self._profile = profile
        self._credentials: Credentials | None = None
        self._attribution_role_arn = attribution_role_arn
        # caller (sanitized) -> (Credentials, unix expiry seconds)
        self._caller_credentials: dict[str, tuple[Credentials, float]] = {}

    @property
    def region(self) -> str:
        return self._region

    @property
    def attribution_enabled(self) -> bool:
        return bool(self._attribution_role_arn)

    def endpoint_base(self) -> str:
        """Regional Bedrock runtime host, e.g. ``https://bedrock-runtime.us-west-2.amazonaws.com``."""
        return f"https://bedrock-runtime.{self._region}.amazonaws.com"

    def control_plane_endpoint_base(self) -> str:
        """Regional Bedrock control-plane host, e.g. ``https://bedrock.us-west-2.amazonaws.com``.

        Distinct from ``endpoint_base()`` (the ``bedrock-runtime`` data-plane
        host used for InvokeModel/Converse): control-plane operations like
        ``ListInferenceProfiles`` (issue #1589) live under the plain
        ``bedrock`` service host. Both sign under the same SigV4 service name
        (``bedrock``), so ``sign()`` works unchanged for either host.
        """
        return f"https://bedrock.{self._region}.amazonaws.com"

    def _resolve_credentials(self) -> Credentials:
        if self._credentials is not None:
            return self._credentials
        try:
            import boto3
        except ImportError as exc:  # pragma: no cover - boto3 is a hard dep
            raise BedrockSigningError(
                "boto3 is required for Bedrock SigV4 signing. "
                'Install with: pip install "headroom-ai[bedrock]"'
            ) from exc

        session = boto3.Session(profile_name=self._profile, region_name=self._region)
        creds = session.get_credentials()
        if creds is None:
            raise BedrockSigningError(
                "No AWS credentials found for Bedrock signing. Configure the "
                "default credential chain (env vars, ~/.aws/credentials, SSO, "
                "or an instance/task role)."
            )
        self._credentials = creds
        return creds

    @staticmethod
    def resolve_caller(
        headers: dict[str, str],
        caller_map: "CloudTrailCallerMap | None" = None,
    ) -> str | None:
        """Resolve + sanitize a caller identity from inbound headers.

        Priority:
        1. ``x-headroom-caller`` header (explicit, set by the client).
        2. CloudTrail-based access-key-ID map (automatic, no client config).
        3. ``None`` → falls back to unattributed signing.

        The result is sanitized to the ``RoleSessionName``/``SourceIdentity``
        character set (``[\\w+=,.@-]``, 2-64 chars).
        """
        # 1. Explicit header.
        raw = next(
            (v for k, v in headers.items() if k.lower() == CALLER_HEADER), None
        )
        if raw and raw.strip():
            sanitized = re.sub(r"[^\w+=,.@-]", "-", raw.strip())[:64]
            if len(sanitized) >= 2 and _SESSION_NAME_RE.match(sanitized):
                return sanitized

        # 2. CloudTrail map — derive from the SigV4 Authorization header.
        if caller_map is not None:
            auth = next(
                (v for k, v in headers.items() if k.lower() == "authorization"), None
            )
            name = caller_map.resolve(auth)
            if name:
                return name

        return None

    def _resolve_credentials_for_caller(self, caller: str) -> Credentials:
        """Return cached (or freshly assumed) per-caller temporary credentials.

        Raises ``BedrockSigningError`` on any AssumeRole failure (missing
        boto3, denied trust policy, throttling, …) — callers MUST catch this
        and fall back to ``_resolve_credentials()`` (the base chain) rather
        than propagate, per the fail-open-on-attribution design (see module
        docstring).
        """
        cached = self._caller_credentials.get(caller)
        if cached is not None:
            creds, expires_at = cached
            if expires_at - time.monotonic() > _CALLER_CREDENTIAL_REFRESH_MARGIN_SECONDS:
                return creds

        try:
            import boto3
        except ImportError as exc:  # pragma: no cover - boto3 is a hard dep
            raise BedrockSigningError(
                "boto3 is required for Bedrock SigV4 signing. "
                'Install with: pip install "headroom-ai[bedrock]"'
            ) from exc

        session = boto3.Session(profile_name=self._profile, region_name=self._region)
        sts = session.client("sts", region_name=self._region)
        try:
            resp = sts.assume_role(
                RoleArn=self._attribution_role_arn,
                RoleSessionName=caller,
                SourceIdentity=caller,
            )
        except Exception as exc:
            raise BedrockSigningError(
                f"sts:AssumeRole for caller {caller!r} on "
                f"{self._attribution_role_arn!r} failed: {exc}"
            ) from exc

        from botocore.credentials import Credentials as BotoCredentials

        creds_dict = resp["Credentials"]
        creds = BotoCredentials(
            access_key=creds_dict["AccessKeyId"],
            secret_key=creds_dict["SecretAccessKey"],
            token=creds_dict["SessionToken"],
        )
        expiration = creds_dict["Expiration"]  # aware datetime
        # STS wall-clock expiry converted to a monotonic deadline: monotonic()
        # is immune to system clock adjustments during the credential's
        # lifetime, so a clock step-back can't make an expired credential
        # look fresh (or vice versa force an early, spurious re-assume).
        seconds_remaining = max(0.0, (expiration.timestamp() - time.time()))
        expires_at = time.monotonic() + seconds_remaining
        self._caller_credentials[caller] = (creds, expires_at)
        return creds

    def _sign_with(
        self,
        creds: Credentials,
        *,
        url: str,
        body: bytes,
        inbound_headers: dict[str, str],
        method: str,
    ) -> dict[str, str]:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        # Preserve everything the caller sent except the headers SigV4 will
        # recompute or that describe the stale (pre-compression) body. Keeping
        # content-type and any x-amzn-bedrock-* / anthropic-* headers matters:
        # Bedrock guardrail headers and the anthropic beta headers travel here.
        passthrough = {
            k: v for k, v in inbound_headers.items() if k.lower() not in _DROP_FOR_SIGNING
        }
        host = urlsplit(url).netloc
        passthrough["host"] = host

        aws_request = AWSRequest(method=method, url=url, data=body, headers=passthrough)
        SigV4Auth(creds, _SERVICE, self._region).add_auth(aws_request)
        return dict(aws_request.headers.items())

    def sign(
        self,
        *,
        url: str,
        body: bytes = b"",
        inbound_headers: dict[str, str],
        method: str = "POST",
    ) -> dict[str, str]:
        """Return outbound headers carrying a fresh SigV4 signature for ``body``.

        Signs with the base credential chain (no per-caller attribution — see
        ``sign_for_caller`` for that). Args are as in ``sign_for_caller``.

        Raises:
            BedrockSigningError: if credentials cannot be resolved.
        """
        creds = self._resolve_credentials()
        return self._sign_with(
            creds, url=url, body=body, inbound_headers=inbound_headers, method=method
        )

    def sign_for_caller(
        self,
        *,
        url: str,
        body: bytes = b"",
        inbound_headers: dict[str, str],
        method: str = "POST",
        caller: str | None,
    ) -> tuple[dict[str, str], str]:
        """Sign for a resolved caller when attribution is configured, else base creds.

        Returns ``(signed_headers, attributed_caller_or_"unattributed")``. The
        second element is metrics/logging metadata for the ``CallerIdentity``
        dimension — it never affects the request itself, which always gets
        forwarded (signed one way or another; see module docstring on the
        fail-open design).

        Falls back to ``sign()`` (base credential chain, unattributed) when:
          * attribution isn't configured (no ``attribution_role_arn``), or
          * ``caller`` is ``None`` (header absent/unresolvable), or
          * the ``sts:AssumeRole`` call itself fails for any reason.

        Args are as in ``sign()``, plus ``caller`` — the pre-resolved,
        sanitized identity from ``resolve_caller(inbound_headers)`` (resolved
        by the handler before headers are stripped for forwarding, since
        ``CALLER_HEADER`` doesn't survive to this point otherwise).
        """
        if self.attribution_enabled and caller is not None:
            try:
                creds = self._resolve_credentials_for_caller(caller)
                signed = self._sign_with(
                    creds, url=url, body=body, inbound_headers=inbound_headers, method=method
                )
                return signed, caller
            except BedrockSigningError as exc:
                logger.warning(
                    "Bedrock attribution AssumeRole failed for caller %r, "
                    "falling back to base credentials: %s",
                    caller,
                    exc,
                )
        signed = self.sign(url=url, body=body, inbound_headers=inbound_headers, method=method)
        return signed, "unattributed"
