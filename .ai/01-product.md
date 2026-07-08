# 01 — Product: what this fork is for

## What upstream Headroom is (one paragraph, for orientation only)

[Headroom](https://github.com/headroomlabs-ai/headroom) is an open-source
context-compression layer for LLM applications: a library, a local proxy, an
MCP server, and agent-wrapping CLI (`headroom wrap claude|codex|...`) that
shrinks tool output, logs, and RAG chunks before they reach the model —
typically 60-95% fewer tokens on structured data, 15-20% on coding-agent
traffic — while keeping answers unchanged (compression is reversible via
CCR). It supports Anthropic, OpenAI, Gemini, Vertex, Bedrock, and more as
backends. None of that is re-explained in `.ai/` — see upstream's own
`docs/content/docs/*.mdx`, `README.md`, and `architecture.mdx` for it.

## What Wematch needed that upstream didn't have

Wematch (see the pilot spec, `wematch-bedrock-proxy-pilot-spec.md`) wants to
run Headroom as the optimization layer in front of AWS Bedrock for internal
Claude Code usage and backend services, to measure real cost savings from
compression + prompt caching. Two upstream gaps blocked that, plus one
Wematch-specific requirement upstream had no reason to build:

1. **Bedrock-native HTTP surface was incomplete.** Claude Code in Bedrock
   mode (`CLAUDE_CODE_USE_BEDROCK=1`) talks SigV4-signed
   `POST /model/{id}/invoke[-with-response-stream]` and
   `GET /inference-profiles` — not the Anthropic-shaped `/v1/messages` route
   Headroom served natively. Without `/inference-profiles`, Claude Code's
   auto-mode classifier failed closed with "could not evaluate this action."
   (Issue [#1589](https://github.com/headroomlabs-ai/headroom/issues/1589).)
2. **Compressing the body breaks the caller's SigV4 signature** (the
   signature hashes the body), so a compressing proxy sitting in front of
   raw AWS Bedrock needs to re-sign post-compression or every request 403s.
   Upstream had an open, unmerged fix for this
   ([#1220](https://github.com/headroomlabs-ai/headroom/issues/1220)).
3. **Wematch-specific: per-developer cost attribution must survive the
   proxy.** `infra-app` (Wematch's internal platform) has an existing exact,
   cache-aware Bedrock cost dashboard that reads AWS's own Bedrock invocation
   log and attributes every dollar to the IAM identity that signed the call.
   A proxy that re-signs every request with one shared credential (the
   natural, secure default) collapses every developer's traffic into that
   one identity — silently breaking the dashboard's entire reason for
   existing. Nothing upstream needed to solve this, because no other
   Headroom deployment has a downstream system reading Bedrock's invocation
   log for per-identity attribution. This is the one piece Wematch had to
   design and build itself, not adapt from an existing upstream patch.

## What "our layer" actually is

Everything under `.ai/02` through `.ai/05` — three things, in the same
files upstream already had (`headroom/proxy/bedrock_signer.py`,
`headroom/proxy/handlers/bedrock.py`, `headroom/providers/proxy_routes.py`,
plus the CLI/config wiring in `headroom/cli/proxy.py` and
`headroom/proxy/{models,server}.py`):

- The `GET /inference-profiles` route (new file content, `.ai/04`).
- SigV4 re-signing, rebased from upstream's own unmerged PR, not written
  from scratch (`.ai/03`).
- Per-caller `sts:AssumeRole`/`SourceIdentity` attribution — the one
  genuinely new piece of design in this fork (`.ai/05`).

We did **not** fork to change compression behavior, add a new provider, or
modify anything outside the Bedrock code path. A task that isn't about
Bedrock signing/routing/attribution belongs to upstream Headroom's own docs,
not this `.ai/` folder.

## Where the rest of the pilot lives

This repo is the proxy's source code only. The pilot as a whole spans three
repos:

| Repo                                        | Owns                                                                                                                                                                |
| ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `wematch/headroom` (this repo)              | The proxy itself: native routes, signing, per-caller attribution                                                                                                    |
| `wematch/infra-app`                         | `bedrock_invocation_daily` cost pipeline, the `usernameFromArn()` fix that makes the dashboard resolve `assumed-role/headroom-proxy-attribution/<caller>` correctly |
| `wematch/wematch-terraform-cloud-launchpad` | The `headroom-proxy-attribution` IAM role + trust policy; eventually the ECS service running this proxy                                                             |
