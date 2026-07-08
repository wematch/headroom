# 08 — Decisions (ADR log)

One entry per decision. Never delete an entry — supersede it
("Superseded by ADR-00N") so the history survives.

---

## ADR-001: Target the Python proxy, not the Rust proxy

**Context.** Upstream Headroom is mid-migration to a Rust proxy implementation
(`crates/headroom-proxy`, Axum-based) that already has native Bedrock
routes and SigV4 signing merged (`crates/headroom-proxy/src/bedrock/`,
including `sigv4.rs`) — but still lacks `/inference-profiles`, and its
overall Bedrock/Vertex support (Phase D/E per
`REALIGNMENT/06-phase-D-bedrock-vertex.md`) is described as partial and
newer than the stable Python path.

**Decision.** All four patches (native routes, SigV4 re-sign, cachePoint
injection, STS/botocore preflight) and the per-caller attribution feature
target the **Python** proxy (`headroom/proxy/`, `headroom/cli/`), not the
Rust one.

**Reason.** The Python path is what `headroom wrap claude` already uses in
production, has a mature test suite we can extend safely, and two of the
four needed patches already existed as ready-to-rebase, unmerged upstream
PRs (#1220, #1390) targeting Python — not Rust. Building on Rust would have
meant writing everything from scratch against a moving target with less
established test coverage, for zero savings on the two patches that already
had a Python-side starting point. If upstream's Rust migration reaches
parity and stability, revisit — but that's a new decision, not an amendment
to this one.

---

## ADR-002: Rebase two unmerged upstream PRs instead of writing from scratch

**Context.** Initial research assumed all four "Headroom broken on Bedrock"
issues cited in the pilot spec needed original patches. Investigation of the
actual upstream repo found:

- Issue #1551 (STS/botocore preflight): already fixed and merged into
  upstream `main` on 2026-07-02 (PR #1553) — before we forked. No work
  needed.
- Issue #1220 (SigV4 re-sign): an **unmerged PR** exists
  (`feat/wrap-claude-bedrock`, 945 additions across 16 files), marked
  `mergeable: CONFLICTING` against current `main`.
- Issue #1345 / PR #1390 (cachePoint preservation): an **unmerged PR**
  exists (`fix/1345-bedrock-cache-markers`), marked `mergeable: MERGEABLE`.
- Issue #1589 (native routes): partial — the Rust proxy has some of this
  (see ADR-001), but nothing on the Python side, and no existing PR to
  rebase.

**Decision.** Rebased PR #1390 (clean merge, no conflicts) and PR #1220
(one real conflict, in `headroom/cli/wrap.py`) onto our fork point
(`48201345`) rather than reimplementing either from scratch. Wrote
`/inference-profiles` (issue #1589's remaining gap) as new code, since no
upstream PR existed for it.

**Reason.** Both PRs were well-scoped, already tested (PR #1390 shipped 197
lines of tests; PR #1220 shipped its own CLI test coverage), and functionally
correct for our needs — reimplementing them would have duplicated real
engineering for no benefit and risked subtly diverging from behavior
upstream reviewers had already reasoned about. The one merge conflict (in
`_restore_claude_wrap_base_url`/`unwrap_claude`, where our fork point's
issue-#1768 stale-marker fix and PR #1220's `bedrock_mode` parameter both
touched the same function signature and call sites) was resolved by keeping
both: `_key_override` (from #1768) combined with `bedrock_mode` (from
#1220) in every call site, rather than dropping either.

**Note on test fallout.** Rebasing PR #1220 surfaced two pre-existing
regressions in `_clear_claude_mode_env` (a test fixture in
`test_wrap_claude_vertex_proxy_env.py`) that never cleared
`CLAUDE_CODE_USE_BEDROCK`/`ANTHROPIC_BEDROCK_BASE_URL` — so those tests
silently depended on the developer's shell not having Bedrock mode active.
Fixed as part of this rebase (it directly blocked verifying our own work).
Two *other* failures
(`test_wrap_marker_is_stale_when_pid_reused`,
`test_wrap_codex_prepare_only_registers_serena_when_uvx_exists`) were
confirmed via a clean `upstream/main` worktree checkout to **predate** our
changes entirely (unrelated to Bedrock, present before any of our commits)
— left as-is; not this fork's problem to fix, and fixing them would be
scope creep into unrelated upstream test infrastructure.

---

## ADR-003: `sts:AssumeRole` + `SourceIdentity`, not a parallel attribution log

**Context.** The first design for per-caller cost attribution (documented
in the pilot spec's v2, superseded before this repo's code was written) had
the proxy extract the caller from the SigV4 `Authorization` header itself,
write a separate CloudWatch Logs attribution stream keyed by that caller,
and have `infra-app`'s cost dashboard cross-reference the two logs at query
time.

That design had two problems, found during spec review (not during coding —
see the pilot spec's own v2→v3 changelog for the full discussion):

1. **Factually wrong assumption.** An inbound SigV4 `Authorization` header's
   `Credential=` field contains only an access-key-id — never a session name.
   Assumed-role callers (the common case for both Claude Code and ECS task
   roles) have no session identity recoverable from that header at all.
2. **Architecturally heavier than necessary.** A parallel log + cross-reference
   step duplicates the attribution source of truth instead of reusing the
   one AWS already writes.

**Decision.** The caller comes from an explicit `x-headroom-caller` request
header (client-supplied, via `ANTHROPIC_CUSTOM_HEADERS`), and attribution
happens via `sts:AssumeRole` + `SourceIdentity` on a dedicated
`headroom-proxy-attribution` IAM role (provisioned in
`wematch-terraform-cloud-launchpad`) — writing the caller directly into the
identity AWS's own Bedrock invocation log records, with a one-line change to
`infra-app`'s existing `usernameFromArn()` to read it back out correctly.

**Reason.** No parallel logging pipeline to build, run, or reconcile — the
existing cost dashboard keeps working unmodified for proxied traffic once
`usernameFromArn()` is patched (see `.ai/05-caller-attribution.md`). The
`x-headroom-caller` header is honest about its trust level (spoofable
inside the network boundary, explicitly documented as cost-attribution-only,
never authorization) rather than relying on a signature field that doesn't
actually carry the information needed.

**Superseded design artifacts** (kept for context, not implemented): the
pilot spec's v2 draft is the historical record of the rejected
parallel-log approach; do not resurrect it without a new ADR explaining why
the reasons above no longer apply.
