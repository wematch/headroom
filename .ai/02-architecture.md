# 02 — Architecture: where our code sits in the upstream proxy

## The composition point

`HeadroomProxy` (`headroom/proxy/server.py:623`) is a mixin bag:

```python
class HeadroomProxy(
    StreamingMixin,
    AnthropicHandlerMixin,
    OpenAIHandlerMixin,
    GeminiHandlerMixin,
    BatchHandlerMixin,
    BedrockHandlerMixin,     # <- our entire surface lives in this one mixin
):
```

Everything Bedrock-specific — routing, compression call-in, signing,
attribution — lives in `BedrockHandlerMixin`
(`headroom/proxy/handlers/bedrock.py`). We never touched the other
mixins, `HeadroomProxy.__init__`, or anything provider-agnostic (the
compression pipeline itself, `anthropic_pipeline`, is called *into* from
`BedrockHandlerMixin`, not modified). This is the load-bearing fact for
anyone extending this fork: **if a change isn't inside `bedrock.py`,
`bedrock_signer.py`, or the Bedrock-specific block of `proxy_routes.py`,
it's touching upstream code, not our layer** — proceed carefully and check
`.ai/08-decisions.md` first.

## Request flow (direct-to-AWS signing mode, `--bedrock-sign`)

```
Claude Code / backend service
  │  SigV4-signed POST /model/{id}/invoke[-with-response-stream]
  │  or GET /inference-profiles
  ▼
FastAPI route (providers/proxy_routes.py, registered only when
bedrock_sign or bedrock_api_url is configured — see .ai/04)
  ▼
BedrockHandlerMixin.handle_bedrock_invoke()          [bedrock.py]
  or .handle_bedrock_list_inference_profiles()
  │
  ├─ 1. Resolve caller from RAW headers (before stripping) — .ai/05
  │     BedrockSigner.resolve_caller(raw_headers) -> str | None
  │
  ├─ 2. Compress (invoke only; inference-profiles has no body)
  │     self.anthropic_pipeline.apply(...) — the SAME pipeline
  │     /v1/messages uses. No Bedrock-specific compression logic.
  │
  ├─ 3. Sign the POST-COMPRESSION bytes
  │     BedrockSigner.sign_for_caller(caller=...) — .ai/03, .ai/05
  │       → per-caller sts:AssumeRole creds if attribution configured
  │         and caller resolved, else base credential chain
  │
  ▼
_forward_bedrock() — byte-faithful httpx reverse-proxy to the regional
  AWS endpoint (bedrock-runtime.<region>.amazonaws.com for InvokeModel,
  bedrock.<region>.amazonaws.com for inference-profiles — .ai/03)
  ▼
AWS Bedrock — verifies SigV4, executes, writes ONE record to
  /aws/bedrock/model-invocations (identity.arn = whichever credentials
  signed — this is the log infra-app's cost dashboard reads; see .ai/05)
```

## Component map (this fork's files only)

| File                                 | Role                                                                                                                                                        |
| ------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `headroom/proxy/bedrock_signer.py`   | `BedrockSigner`: SigV4 signing, base + per-caller credential resolution, caller-header parsing/sanitizing                                                   |
| `headroom/proxy/handlers/bedrock.py` | `BedrockHandlerMixin`: the three HTTP handlers (`invoke`, `invoke-with-response-stream`, `list-inference-profiles`), compression call-in, metrics recording |
| `headroom/providers/proxy_routes.py` | Route registration for the three Bedrock paths (conditional on config — see `.ai/04`)                                                                       |
| `headroom/proxy/models.py`           | `ProxyConfig` fields: `bedrock_sign`, `bedrock_attribution_role_arn`, `bedrock_region`, `bedrock_profile`, `bedrock_api_url`                                |
| `headroom/cli/proxy.py`              | `--bedrock-sign`, `--bedrock-attribution-role-arn` click options → `ProxyConfig`                                                                            |
| `headroom/proxy/server.py`           | The argparse (binary/standalone) config path mirrors the click path 1:1 for the same two flags                                                              |

## Two forwarding modes — know which one you're reading code for

Every Bedrock handler branches on `_bedrock_signing_enabled()`
(`bedrock.py:55`):

| Mode                  | Config                                       | Who signs                                                                                 | Attribution possible?                                |
| --------------------- | -------------------------------------------- | ----------------------------------------------------------------------------------------- | ---------------------------------------------------- |
| Gateway passthrough   | `--bedrock-api-url` set                      | The gateway (LiteLLM, LocalStack, a corporate proxy) — Headroom forwards headers verbatim | No — out of scope, the gateway owns identity         |
| Direct-to-AWS signing | `--bedrock-sign` set, no `--bedrock-api-url` | Headroom, via `BedrockSigner`                                                             | Yes, if `--bedrock-attribution-role-arn` is also set |

`bedrock_api_url` always wins if both are set (explicit gateway = forward
verbatim, never re-sign — see `_bedrock_signing_enabled`). The Wematch pilot
only uses direct-to-AWS signing mode; gateway mode is untouched upstream
behavior.

## What's NOT here

- The compression pipeline itself (`anthropic_pipeline`, `SmartCrusher`,
  `Kompress`, CCR) — upstream, unmodified, documented in upstream's
  `architecture.mdx`.
- Any non-Bedrock provider/backend (Anthropic direct, OpenAI, Gemini,
  Vertex, LiteLLM, any-llm) — upstream, unmodified.
- The Rust proxy (`crates/headroom-proxy`) — upstream is mid-migration to a
  Rust implementation that already has native SigV4 for Bedrock; this fork
  targets the **Python** proxy only, per the decision in `.ai/08-decisions.md`
  (ADR-001).
