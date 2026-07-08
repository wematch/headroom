# 03 — `BedrockSigner`: SigV4 re-signing

File: `headroom/proxy/bedrock_signer.py` (326 lines).

## Why this module exists

Bedrock InvokeModel/Converse requests are SigV4-signed, and the signature
covers a SHA-256 hash of the request body. Headroom's whole job is to
rewrite that body (compression). Rewrite the body, invalidate the
signature, get a 403 `InvalidSignatureException` from AWS. `BedrockSigner`
re-signs the **post-compression** bytes so the signature AWS sees matches
the bytes AWS receives.

This was upstream issue [#1220](https://github.com/headroomlabs-ai/headroom/issues/1220) —
we rebased upstream's own unmerged PR for the base signing logic (see
`.ai/08-decisions.md`, ADR-002), then added the per-caller attribution layer
on top (new to this fork — no upstream equivalent).

## Two credential paths, one signing primitive

`BedrockSigner` has two ways to get AWS credentials, both bottoming out in
the same `_sign_with()` helper:

| Path       | Method                        | Credential source                                                                                                       | Cached how                                                                                            |
| ---------- | ----------------------------- | ----------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Base       | `sign()`                      | `boto3.Session().get_credentials()` — the standard chain (env vars, `~/.aws/credentials`, SSO, IMDS, ECS/EKS task role) | Resolved once per process, in `_credentials` (`bedrock_signer.py:138`)                                |
| Per-caller | `sign_for_caller(caller=...)` | `sts:AssumeRole` on `attribution_role_arn`, with `RoleSessionName`/`SourceIdentity` = `caller`                          | One entry per caller in `_caller_credentials: dict[str, tuple[Credentials, float]]`, refreshed ~55min |

`sign_for_caller` is the one every Bedrock handler actually calls. It falls
back to `sign()` (the base path) whenever attribution isn't configured,
`caller` is `None`, or the `AssumeRole` call itself fails — see
`.ai/05-caller-attribution.md` for the fallback design in full; this file
covers signing mechanics only.

## `_sign_with()` — the shared signing primitive (`bedrock_signer.py:237`)

Takes already-resolved `Credentials` (either path) plus `url`/`body`/
`inbound_headers`/`method`, and:

1. Strips `_DROP_FOR_SIGNING` (`host`, `authorization`, `x-amz-date`,
   `x-amz-security-token`, `x-amz-content-sha256`, `content-length`,
   `content-encoding`, `accept-encoding`, `connection`) — these are either
   stale (describe the pre-compression body / old signature) or
   recomputed by SigV4 itself.
2. Sets `host` from the target URL (not the inbound request's Host — we're
   forwarding to a different host: the regional Bedrock endpoint).
3. Builds a `botocore.awsrequest.AWSRequest` and calls
   `SigV4Auth(creds, "bedrock", region).add_auth(...)`.
4. Returns the signed header dict — everything that survived stripping
   (`content-type`, Bedrock guardrail headers `x-amzn-bedrock-*`, Anthropic
   beta headers) plus the fresh `Authorization`/`X-Amz-Date`/etc.

Passthrough headers matter: Bedrock guardrails and the 1M-context beta
header travel through `inbound_headers` and must both survive stripping
*and* end up in `SignedHeaders` — see
`tests/test_proxy/test_bedrock_signer.py::test_signed_headers_list_includes_passthrough`
for the regression this guards against (a header present in the request
but missing from `SignedHeaders` gets rejected by AWS).

## Two Bedrock hosts, same signing

- `endpoint_base()` → `bedrock-runtime.<region>.amazonaws.com` — the
  data-plane host for InvokeModel/Converse.
- `control_plane_endpoint_base()` → `bedrock.<region>.amazonaws.com` — the
  control-plane host for `ListInferenceProfiles` (see `.ai/04`).

Both sign under the same SigV4 service name (`"bedrock"`,
`bedrock_signer.py:49`), so nothing in the signer itself branches on which
host it's signing for — only the caller (`bedrock.py`) picks which base URL
to build the request against.

## `resolve_caller()` — pure, static, no I/O

`BedrockSigner.resolve_caller(headers: dict[str, str]) -> str | None`
(`bedrock_signer.py:160`) reads `x-headroom-caller` (case-insensitive),
sanitizes to the `RoleSessionName`/`SourceIdentity` character set
(`[\w+=,.@-]`, 2-64 chars — replaces anything else with `-`, then
truncates), and returns `None` if the header is absent or the sanitized
result is too short to be meaningful. It's a `@staticmethod` deliberately —
callers resolve it from **raw** request headers before any header-stripping
happens, since `x-headroom-*` headers get stripped before forwarding (see
`.ai/04` and `.ai/05` for exactly where in the handler this must happen).

## Failure modes and what they do

| Failure                                     | What happens                                                                                                                                                                                                     |
| ------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| No boto3 installed                          | `BedrockSigningError` — raised, not swallowed. There's a working fallback for missing *attribution*, but boto3 itself is a hard dependency of the whole signing feature (see `pyproject.toml`'s `bedrock` extra) |
| No credentials in the base chain            | `sign()` raises `BedrockSigningError` — the proxy logs it and returns 500. No silent unsigned forward (AWS would 403 it anyway)                                                                                  |
| `AssumeRole` denied/throttled/any exception | `sign_for_caller()` catches it internally, logs a warning, falls back to `sign()` (base creds) — the request still gets forwarded and signed, just unattributed. Never propagates, never blocks                  |

## Tests

`tests/test_proxy/test_bedrock_signer.py` — pure unit tests, no proxy app,
no `headroom._core`, botocore is the only real dependency. Covers signing
mechanics (host, signature-changes-with-body, stale-header stripping,
passthrough survival, `SignedHeaders` completeness, missing-credentials
error) and the full caller-attribution surface (see `.ai/05` for what those
specifically assert).
