# 05 — Per-caller cost attribution via `sts:AssumeRole`

This is the piece with no upstream equivalent — designed for Wematch's
pilot, not adapted from an existing Headroom patch. Read this file before
touching anything attribution-related; it explains the *why* the code
comments only gesture at.

## The problem in one sentence

If every request this proxy re-signs uses the same AWS credentials, AWS's
own Bedrock invocation log attributes every proxied developer's spend to
one identity — silently breaking Wematch's existing per-developer cost
dashboard, which reads that exact log.

## Why this couldn't be "just don't share credentials"

The natural, secure default for a compressing proxy is: one task role,
scoped credentials, nothing client-supplied ever touches AWS. That's
correct for security. It's also exactly what breaks attribution — Bedrock's
`/aws/bedrock/model-invocations` log writes `identity.arn` as *whoever's
credentials signed the call*, not any request-level metadata. There's no
way to keep one shared identity and still get AWS to log per-developer
detail; the identity IS the attribution key.

## The mechanism: assume a role per caller, not per proxy

Instead of one identity for the whole proxy, `BedrockSigner` assumes
a **shared IAM role** (`headroom-proxy-attribution`, provisioned in
`wematch-terraform-cloud-launchpad`, not this repo) once per distinct
caller, setting:

- `RoleSessionName = <caller>`
- `SourceIdentity = <caller>`

AWS's Bedrock invocation log then records
`identity.arn = arn:aws:sts::<acct>:assumed-role/headroom-proxy-attribution/<caller>`
— the **same log** the existing cost dashboard already reads, with the real
developer's name in the session-name slot instead of a random per-call
string. No new logging pipeline, no parallel ingestion path — this was a
deliberate design decision over an earlier plan that had the proxy emit its
own attribution log; see ADR-003 in `.ai/08-decisions.md` for the version
that was rejected and why.

## Where the caller comes from

`x-headroom-caller` request header (`CALLER_HEADER` in
`bedrock_signer.py`). Pilot volunteers set it via:

```bash
ANTHROPIC_CUSTOM_HEADERS="x-headroom-caller: DimaS"
```

which Claude Code attaches to every outbound request. It is
**cost-attribution metadata only, never an authorization input** — anything
inside the proxy's network trust boundary can spoof it, which is an
acceptable trust level for "whose spend is this" and an unacceptable one
for "who is allowed to do this." Nothing in this fork treats it as the
latter; if you're extending this code, don't start.

## The critical ordering: resolve BEFORE stripping

`x-headroom-*` headers (including `x-headroom-caller`) get stripped before
forwarding to AWS (`_strip_internal_headers` — internal Headroom signals
should never leak upstream). Both Bedrock handlers therefore call
`BedrockSigner.resolve_caller()` on the **raw** header dict, captured before
stripping:

```python
raw_headers = dict(request.headers.items())
caller = BedrockSigner.resolve_caller(raw_headers)   # BEFORE stripping
in_headers = _strip_internal_headers(raw_headers)     # caller header now gone
```

See `handle_bedrock_invoke` and `handle_bedrock_list_inference_profiles` in
`headroom/proxy/handlers/bedrock.py` — both follow this order. If you add a
third Bedrock entry point, this is the mistake to not make: resolving the
caller after stripping silently and permanently loses attribution for that
path, with no error, no log line, nothing to notice.

## The fail-open contract

Attribution loss is designed to be **visible and rare, not structurally
impossible**. `sign_for_caller()` (see `.ai/03`) returns
`(headers, "unattributed")` — never raises, never blocks the request —
whenever:

- Attribution isn't configured (`--bedrock-attribution-role-arn` unset).
- The caller header is absent or sanitizes to nothing meaningful.
- The `sts:AssumeRole` call itself fails for ANY reason (denied trust
  policy, throttled, network error, malformed role ARN).

The attributed-or-`"unattributed"` result flows into
`RequestOutcome.tags["caller_identity"]` (`bedrock.py`, in
`handle_bedrock_invoke`'s metrics block) — a **cross-check** signal for the
proxy's own dashboards, not the source of truth (that's always AWS's
invocation log, via the credentials actually used to sign).

## Credential caching

`BedrockSigner._caller_credentials: dict[str, tuple[Credentials, float]]`
— one AWS session per caller, not per request. AssumeRole's default session
duration is 1h; the signer refreshes at `expires_at - 5min` (see
`_CALLER_CREDENTIAL_REFRESH_MARGIN_SECONDS`), so an active caller costs one
STS round-trip roughly every 55 minutes, not one per request. Expiry is
tracked via `time.monotonic()`, not wall-clock time — deliberately, so a
system clock adjustment mid-session can't make an expired credential look
fresh or force a spurious early re-assume (see the comment at
`bedrock_signer.py:228`).

## The one dependency outside this repo

None of this works unless `usernameFromArn()` in `infra-app`'s
`services/sync/bedrock_invocation_sync.go` is patched to treat
`headroom-proxy-attribution`'s session-name segment as the real identity
instead of collapsing every `assumed-role/<RoleName>/<sessionName>` ARN to
`<RoleName>` (the correct behavior for every *other* role in the account,
where the session name is a meaningless random string). That patch:

```go
const headroomAttributionRoleName = "headroom-proxy-attribution"
// ...
if roleName == headroomAttributionRoleName && sessionName != "" {
    return sessionName
}
return roleName
```

already merged into `infra-app`'s `master` (PR #28, before this repo's
attribution feature was written) — see that repo's own commit history, not
duplicated here. If you're testing end-to-end attribution and the dashboard
shows every pilot developer under one row labeled `headroom-proxy-attribution`,
this is the first thing to check — it means that patch either didn't land or
regressed.

## Tests

`tests/test_proxy/test_bedrock_signer.py` (the attribution section, below
the base-signing tests): `resolve_caller` sanitization edge cases
(case-insensitive header, empty/whitespace, spaces, disallowed characters,
truncation at 64 chars, all-disallowed → `None`); `sign_for_caller`'s
`AssumeRole` call shape (`RoleArn`/`RoleSessionName`/`SourceIdentity`);
credential caching across repeated calls for the same caller; separate
cache entries per distinct caller; forced re-assume near expiry; and both
fallback paths (`caller=None`, `AssumeRole` failure) landing on base
credentials with `"unattributed"`.
