# `.ai/` index — Wematch's Bedrock attribution fork

This `.ai/` folder documents **only the Wematch fork's additions** on top of
upstream [`headroomlabs-ai/headroom`](https://github.com/headroomlabs-ai/headroom)
— the Bedrock proxy pilot: native routes, SigV4 re-signing, cache-marker
injection, and per-caller cost attribution via `sts:AssumeRole`. It does
**not** re-document upstream Headroom (compression pipeline, other
providers, CLI framework, MCP server, Rust core, dashboard) — that's
already documented at [headroom-docs.vercel.app/docs](https://headroom-docs.vercel.app/docs)
and in this repo's own `docs/content/docs/*.mdx` + `README.md`. See
`.ai/01-product.md` for exactly where the line between "upstream" and "our
layer" is drawn.

## File table

| #    | File                       | Contents                                                                                             | Read when                                                                                         |
| ---- | -------------------------- | ---------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `00` | `00-index.md`              | This file: routing table + Current State                                                             | Always, first                                                                                     |
| `01` | `01-product.md`            | Why this fork exists, what it adds, upstream vs. ours                                                | Always                                                                                            |
| `02` | `02-architecture.md`       | Where our code sits in upstream's proxy/handler stack, request flow                                  | Always, before touching bedrock code                                                              |
| `03` | `03-bedrock-signer.md`     | `BedrockSigner`: SigV4 re-sign, base + per-caller credential paths                                   | Working on signing, credentials, or `bedrock_signer.py`                                           |
| `04` | `04-native-routes.md`      | The Bedrock-native HTTP surface (`/model/{id}/invoke[-with-response-stream]`, `/inference-profiles`) | Working on `handlers/bedrock.py` or `providers/proxy_routes.py`'s Bedrock block                   |
| `05` | `05-caller-attribution.md` | The `sts:AssumeRole` + `SourceIdentity` attribution mechanism end to end                             | Working on the pilot's cost-attribution behavior, or wiring up the AWS side (IAM role, infra-app) |
| `06` | `06-cloudwatch-metrics.md` | The `HeadroomPilot` CloudWatch namespace: what's emitted, batching, alarms                           | Working on pilot observability/alarms, or `bedrock_cloudwatch.py`                                 |
| `08` | `08-decisions.md`          | ADR log — why each design choice was made, including rejected alternatives                           | Before revisiting a decision made below                                                           |

## Current State (2026-07-09)

- **Upstream sync point:** forked from `headroomlabs-ai/headroom` at
  `48201345` (`fix(proxy): keep cache_control bounded + stable so the freeze
  overlay stops busting (#1852)`, 2026-07-03). Our work lives on
  `wematch/bedrock-pilot-patches`, pushed to `origin` (`wematch/headroom`).
- **Native Bedrock routes** (issue [#1589](https://github.com/headroomlabs-ai/headroom/issues/1589)):
  done. `/model/{id}/invoke`, `/invoke-with-response-stream` were already
  covered by the rebased SigV4 patch; `GET /inference-profiles` (the
  remaining gap — the auto-mode classifier's startup call) was written from
  scratch. See `.ai/04-native-routes.md`.
- **SigV4 re-signing** (issue [#1220](https://github.com/headroomlabs-ai/headroom/issues/1220)):
  done, rebased from the upstream PR onto current `main` (one real merge
  conflict in `headroom/cli/wrap.py`, resolved — see ADR-002).
- **cachePoint / `cache_control` preservation** (issue [#1345](https://github.com/headroomlabs-ai/headroom/issues/1345),
  PR [#1390](https://github.com/headroomlabs-ai/headroom/pull/1390)): done,
  clean rebase onto current `main`, no conflicts.
- **STS/botocore preflight** (issue [#1551](https://github.com/headroomlabs-ai/headroom/issues/1551)):
  no work needed — already merged into upstream `main` on 2026-07-02 (PR
  #1553), before we forked.
- **Per-caller cost attribution** (`sts:AssumeRole` + `SourceIdentity`):
  done. `BedrockSigner.sign_for_caller()` resolves a caller from the
  `x-headroom-caller` header, assumes `--bedrock-attribution-role-arn` with
  `RoleSessionName`/`SourceIdentity` set to that caller, caches per-caller
  credentials ~55min, and falls back to the base credential chain
  (unattributed) on any resolution or AssumeRole failure. See
  `.ai/05-caller-attribution.md`.
- **CloudWatch metrics** (pilot spec §5.4): done.
  `BedrockCloudWatchMetrics` emits `CallerIdentity` (dimensioned by resolved
  caller or `"unattributed"`) and `Error` under the `HeadroomPilot`
  namespace, batched and flushed on a 30s interval, gated behind
  `--bedrock-cloudwatch-metrics`. See `.ai/06-cloudwatch-metrics.md`.
- **Test status:** 83 bedrock-specific tests passing (`test_bedrock_signer.py`,
  `test_bedrock_inference_profiles.py`, `test_bedrock_passthrough.py`,
  `test_bedrock_cache_markers.py`, `test_bedrock_packaging.py`,
  `test_wrap_claude_bedrock.py`, `test_bedrock_cloudwatch.py`). Two
  pre-existing, unrelated failures in the full `test_cli`/`test_proxy` suite
  (`test_wrap_marker_is_stale_when_pid_reused`,
  `test_wrap_codex_prepare_only_registers_serena_when_uvx_exists`) predate
  our work — confirmed against a clean `upstream/main` checkout; see
  ADR-002's note.
- **Not yet done:** the actual CloudWatch alarms (the metric now exists;
  the alarm resources — threshold, SNS/Slack destination, owner — are
  infra work, tracked as pilot spec §0 items 3-5, not this repo's code);
  Docker image build; ECS Terraform module for the proxy itself (the
  `headroom-proxy-attribution` IAM role is already live — that piece is in
  `infra-app`, not this repo).

## Where the AWS-side half of this lives

This repo owns the proxy's *code*. The IAM role it assumes
(`headroom-proxy-attribution`) and the fix that makes `infra-app`'s existing
Bedrock cost dashboard resolve `assumed-role/headroom-proxy-attribution/<caller>`
correctly (`usernameFromArn()`) live in Wematch's `infra-app` and
`wematch-terraform-cloud-launchpad` repos, not here. `.ai/05-caller-attribution.md`
covers the full loop and links out to those.
