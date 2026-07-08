# AGENTS.md

This is Wematch's fork of upstream [Headroom](https://github.com/headroomlabs-ai/headroom)
(an LLM context-compression proxy/library), with one addition: a Bedrock
code path that adds native AWS Bedrock routes, SigV4 re-signing, and
per-caller AWS cost attribution for an internal Wematch pilot. Everything
outside that Bedrock path is unmodified upstream Headroom.

## Start here

1. `.ai/00-index.md` — the file table and current state of our work.
2. `.ai/01-product.md` — why this fork exists, what it adds, where the line
   between "upstream" and "our layer" is.
3. `.ai/02-architecture.md` — where our code sits inside upstream's proxy
   class and request flow.
4. Then the specific `.ai/0N` file for the task at hand (see the map below).

If the task isn't about Bedrock signing, routing, or cost attribution, this
`.ai/` folder isn't the right place — read upstream's own
`docs/content/docs/*.mdx` and `README.md` instead.

## Documentation map

| #    | File                           | Contents                                                         |
| ---- | ------------------------------ | ---------------------------------------------------------------- |
| `00` | `.ai/00-index.md`              | Routing table + Current State snapshot                           |
| `01` | `.ai/01-product.md`            | Why this fork exists, what it adds, upstream vs. ours            |
| `02` | `.ai/02-architecture.md`       | Where our code sits in upstream's proxy/handler stack            |
| `03` | `.ai/03-bedrock-signer.md`     | SigV4 re-signing, base + per-caller credential paths             |
| `04` | `.ai/04-native-routes.md`      | The Bedrock-native HTTP surface                                  |
| `05` | `.ai/05-caller-attribution.md` | `sts:AssumeRole` + `SourceIdentity` cost attribution, end to end |
| `06` | `.ai/06-cloudwatch-metrics.md` | The `HeadroomPilot` CloudWatch namespace, batching, alarms       |
| `08` | `.ai/08-decisions.md`          | ADR log — why each design choice was made                        |

## Precedence

`CLAUDE.md` holds the hard rules (what not to touch, the attribution
fail-open contract, header-resolution ordering) and wins on any conflict
with this file or `.ai/`. Read it before making a change, not just before
opening a PR.
