# 04 — The Bedrock-native HTTP surface

## The problem this solves

Claude Code in Bedrock mode (`CLAUDE_CODE_USE_BEDROCK=1`) does not speak the
Anthropic-shaped `/v1/messages` route Headroom served natively. It speaks
the AWS Bedrock Runtime API directly:

- `POST /model/{modelId}/invoke`
- `POST /model/{modelId}/invoke-with-response-stream`
- `GET /inference-profiles` (the auto-mode classifier's startup call)

Before this fork, none of these were registered — every hit fell through
to Headroom's generic catch-all passthrough and 404d, and the classifier
failed closed with "Auto mode could not evaluate this action and is
blocking it for safety." This is upstream issue
[#1589](https://github.com/headroomlabs-ai/headroom/issues/1589).

## Where the routes are registered

`headroom/providers/proxy_routes.py`, inside `register_provider_routes()`
(`proxy_routes.py:471`), around line 486-516. Route registration is
**conditional on config**, not always-on:

```python
if getattr(proxy.config, "bedrock_api_url", None) or getattr(
    proxy.config, "bedrock_sign", False
):
    # /model/{model_id:path}/invoke
    # /model/{model_id:path}/invoke-with-response-stream

    if getattr(proxy.config, "bedrock_sign", False):
        # /inference-profiles
```

Two things to notice:

1. **`/model/{id}/invoke[-with-response-stream]` register under EITHER**
   `bedrock_api_url` (gateway mode) **or** `bedrock_sign` (direct-to-AWS
   mode) — both need the InvokeModel routes, just with different signing
   behavior downstream (see `.ai/03`).
2. **`/inference-profiles` registers ONLY under `bedrock_sign`** — a
   gateway configured via `bedrock_api_url` is expected to serve this route
   itself (it's an AWS control-plane call, not something a compression
   pipeline needs to touch). This fork never builds an `/inference-profiles`
   handler for gateway mode.

`{model_id:path}` (not `{model_id}`) is required — inference-profile IDs
contain dots, colons, and slashes (e.g.
`us.anthropic.claude-sonnet-4-5-20250929-v1:0`), and FastAPI's default path
converter would truncate at the first `/`.

## The three handlers (`headroom/proxy/handlers/bedrock.py`)

| Handler                                    | Route                                          | Has a body?                        | Compresses?                                                                                  |
| ------------------------------------------ | ---------------------------------------------- | ---------------------------------- | -------------------------------------------------------------------------------------------- |
| `handle_bedrock_invoke(stream=False)`      | `POST /model/{id}/invoke`                      | Yes — the Anthropic Messages shape | Yes — via `self.anthropic_pipeline.apply()`, the same pipeline `/v1/messages` uses           |
| `handle_bedrock_invoke(stream=True)`       | `POST /model/{id}/invoke-with-response-stream` | Yes                                | Yes, same path — only the response forwarding differs (byte-faithful streaming vs. buffered) |
| `handle_bedrock_list_inference_profiles()` | `GET /inference-profiles`                      | No                                 | No — it's a small metadata listing, not a model call; still needs signing (see below)        |

`handle_bedrock_invoke` is upstream logic (rebased from PR #1220, unchanged
in shape by this fork beyond the caller-attribution hook — see `.ai/05`).
`handle_bedrock_list_inference_profiles` (`bedrock.py:339`) is new code
written for this fork — there was no upstream patch to rebase for it.

## `/inference-profiles`: why it needs a different host

InvokeModel/Converse are **data-plane** operations under
`bedrock-runtime.<region>.amazonaws.com`. `ListInferenceProfiles` is a
**control-plane** operation under `bedrock.<region>.amazonaws.com` — a
different host entirely, even though both sign under the same SigV4 service
name (`"bedrock"`). Confirmed against botocore's own service model:

```python
>>> m.operation_model('ListInferenceProfiles').http
{'method': 'GET', 'requestUri': '/inference-profiles', 'responseCode': 200}
```

`BedrockSigner.control_plane_endpoint_base()` (see `.ai/03`) returns the
`bedrock.` host distinct from `endpoint_base()`'s `bedrock-runtime.` host —
`handle_bedrock_list_inference_profiles` uses the former, `handle_bedrock_invoke`
the latter.

## Why `_forward_bedrock()` needed a `method` parameter

The shared forwarder (`bedrock.py:401`, `_forward_bedrock`) originally
hardcoded `"POST"` (correct for InvokeModel, which always POSTs). Serving a
`GET` route through the same byte-faithful httpx-reverse-proxy pattern
meant parameterizing it: `method: str = "POST"` with `content: bytes = b""`
as the default, so every existing InvokeModel call site is unaffected and
`handle_bedrock_list_inference_profiles` just passes `method="GET"` with no
body.

## Tests

`tests/test_proxy/test_bedrock_inference_profiles.py` — route gating (off
by default, off with only a gateway URL, on with `--bedrock-sign`),
forwarding to the control-plane host (not the runtime host), signed-GET
correctness (no body, valid `Authorization`), query-param passthrough
(`typeEquals`, `nextToken`), and 502-not-500 on upstream connect failure.
