# CLAUDE.md

## What this is

This is Wematch's **fork** of [`headroomlabs-ai/headroom`](https://github.com/headroomlabs-ai/headroom),
an open-source LLM context-compression proxy/library. Upstream Headroom is
unmodified except in one place: **the Bedrock code path**, where this fork
adds native Bedrock-runtime routes, SigV4 re-signing, and per-caller AWS
cost attribution for a Wematch internal pilot (proxying Claude Code +
backend service traffic to AWS Bedrock through this proxy while keeping
per-developer cost attribution intact on the other side).

If your task is about compression internals, other providers, the CLI
framework, MCP, memory, or the Rust core — that's **upstream Headroom**,
documented in `docs/content/docs/*.mdx`, `README.md`, `architecture.mdx`,
and upstream's own issue tracker. This file and `.ai/` only cover the
Bedrock layer Wematch added.

## Repository structure (relevant to our work only)

| Path                                                                                                          | What it is                                                                                               |
| ------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| `headroom/proxy/bedrock_signer.py`                                                                            | SigV4 signing + per-caller AWS credential resolution — our core addition                                 |
| `headroom/proxy/handlers/bedrock.py`                                                                          | The three Bedrock HTTP handlers (invoke, invoke-stream, list-inference-profiles)                         |
| `headroom/proxy/bedrock_cloudwatch.py`                                                                        | `HeadroomPilot` CloudWatch metrics (`CallerIdentity`, `Error`)                                           |
| `headroom/providers/proxy_routes.py`                                                                          | Route registration — the Bedrock block only (~line 486-516) is ours                                      |
| `headroom/proxy/models.py`, `headroom/cli/proxy.py`, `headroom/proxy/server.py`                               | Config/CLI wiring for `--bedrock-sign`, `--bedrock-attribution-role-arn`, `--bedrock-cloudwatch-metrics` |
| `tests/test_proxy/test_bedrock_signer.py`, `test_bedrock_inference_profiles.py`, `test_bedrock_cloudwatch.py` | Tests for the above                                                                                      |
| `.ai/`                                                                                                        | **Read this before touching any of the above.** Documents only our layer                                 |
| everything else                                                                                               | Upstream Headroom, unmodified by us                                                                      |

## How to get context

**Read `.ai/00-index.md` first.** It routes to exactly one file per concern.

| Working on…                                            | Read…                                            |
| ------------------------------------------------------ | ------------------------------------------------ |
| Understanding what this fork adds and why              | `.ai/01-product.md`                              |
| Where our code sits in the upstream proxy stack        | `.ai/02-architecture.md`                         |
| SigV4 signing, credentials, `bedrock_signer.py`        | `.ai/03-bedrock-signer.md`                       |
| Bedrock HTTP routes (`/invoke`, `/inference-profiles`) | `.ai/04-native-routes.md`                        |
| Per-caller cost attribution, `sts:AssumeRole`          | `.ai/05-caller-attribution.md`                   |
| CloudWatch metrics, alarms, `bedrock_cloudwatch.py`    | `.ai/06-cloudwatch-metrics.md`                   |
| Revisiting a past design choice                        | `.ai/08-decisions.md`                            |
| Anything NOT about Bedrock                             | Upstream's own docs — this isn't the right place |

## Dev commands

```bash
uv sync --extra dev --extra bedrock       # deps for the Python proxy + tests
uv run pytest tests/test_proxy/test_bedrock_signer.py tests/test_proxy/test_bedrock_inference_profiles.py tests/test_proxy/test_bedrock_passthrough.py tests/test_bedrock_cache_markers.py tests/test_bedrock_packaging.py -v
uv run pytest tests/test_proxy/ tests/test_cli/ -q     # broader regression check before pushing
```

Always run with `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`,
`AWS_REGION`, `AWS_PROFILE` unset in your shell first
(`env -u ANTHROPIC_BASE_URL -u CLAUDE_CODE_USE_BEDROCK -u AWS_REGION -u AWS_PROFILE`)
— several CLI wrap tests leak your personal Claude Code / AWS environment
otherwise (see `.ai/08-decisions.md`, ADR-002).

## Non-negotiable rules

1. **Don't touch anything outside the Bedrock code path** listed above
   without opening a new `.ai/0N` file for it first — this fork exists to
   stay a small, auditable diff against upstream, not to become a general
   customization surface.
2. **`x-headroom-caller` is a cost-attribution signal, never an
   authorization input.** Anything that starts making an authz decision
   based on it is a security regression — see `.ai/05-caller-attribution.md`.
3. **Attribution must fail open.** Any change to `sign_for_caller()` or its
   callers must preserve: unresolvable caller → unattributed base-credential
   signing → request still forwarded. Never let an attribution failure
   block or unsign a request.
4. **Resolve the caller from raw headers before `_strip_internal_headers`
   runs.** Getting this order wrong silently and permanently breaks
   attribution for whatever new entry point you're adding — see
   `.ai/05-caller-attribution.md`.
5. **Every new patch against upstream code gets a test** and, if it's a
   design decision (not just a bug fix), an ADR in `.ai/08-decisions.md`.
6. **Check upstream first before writing a patch from scratch.** Two of our
   four "fixes" were rebases of upstream's own unmerged PRs, not new code —
   see `.ai/08-decisions.md`, ADR-002.

## Related repos

| Repo                                        | Owns                                                                                                                                                                    |
| ------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `wematch/infra-app`                         | The Bedrock cost-attribution pipeline that reads this proxy's output identity; `usernameFromArn()` (the one piece outside this repo our attribution feature depends on) |
| `wematch/wematch-terraform-cloud-launchpad` | The `headroom-proxy-attribution` IAM role this proxy assumes; eventually the ECS service running this proxy                                                             |
| `headroomlabs-ai/headroom`                  | Upstream — `git remote -v` shows it as `upstream` in this clone                                                                                                         |
