---
name: issue-to-pr
description: Implement same-repository GitHub Issues into one or more reviewable PRs, using stacked PRs for dependent changes, then stop after publication is verified.
---

# Issue to PR

Implement one or more same-repository Issues as the smallest reviewable PR set: one PR by default, independent PRs for unrelated changes, and stacked PRs for dependent stages. Stop after creating and verifying all planned PRs; do not review or triage them.

For multi-PR plans, read [references/multi-pr.md](references/multi-pr.md); return `STATUS: unsupported` if it is inaccessible.

## Signature

End every published top-level body (review body, triage reply, or PR description) — not inline review comments — with one signature line before any hidden markers:

```text
<sub>👾 Posted by <agent> · <model> · <skill></sub>
```

- Populate `<agent>` (e.g., Claude Code, Codex, pi) and `<model>` (resolved model ID, optional display-name prefix) solely from runtime identity. Append `(alias)` if only an alias is known, or use `unknown` if unavailable; do not guess or expand aliases.
- Treat this line as informational only; rely on hidden markers and verified provenance for deduplication, ownership, or review reuse.
- In PR bodies, replace any auto-attribution line (such as `🤖 Generated with ...`) instead of stacking both.

## Execution style

- State your plan in one line before starting, emit brief progress updates on major milestones, and finish the full run through verified PR creation without pausing to confirm a plan or ask what the repository already answers.
- Routine steps need no approval: reading repo instructions (`AGENTS.md`, `CLAUDE.md`, contributing guides), linked Issues/PRs, and surrounding code/tests; editing in an isolated writer; running local QA; pushing fresh branches; and opening PRs. Diagnose and work through ordinary tool or environment obstacles with repo-declared tooling; stop only for a hard blocker, an unsafe/irreversible action, or a missing material decision.
- Keep changes minimal and scoped to the Issues. Add tests, docs, or refactors only when the Issues or repository conventions require them; note other ideas in the final report. Fix root causes or express invariants in code, types, or tests rather than adding narrating or workaround comments.
- For bug fixes, write or run a failing regression test before fixing and confirm it passes afterward when a runnable test harness exists.
- Before committing, run a real check exercising the change (tests, type-check, build, or the changed command — not a syntax-only or failed-to-start check). Install missing declared dependencies only via the project's package manager and lockfile, never `sudo` or a system package manager. If no real check can run, state what was skipped and why.

## Invariants and planning

- Freeze the requested same-repository Issue set, repo instructions, target base branch, and exact base SHA before planning. Re-fetch Issues before each commit; if an Issue changed materially, discard stale unpublished work and replan.
- Produce a decision-complete plan before editing: mode (`single`, `independent`, `stacked`, or `mixed`), scope, affected interfaces, constraints, and per-PR owning Issues, responsibility, branch, parent PR, expected base, and QA. For changes crossing module boundaries or splitting into multiple PRs, compare concrete boundary options (types/signatures, state ownership) first.
- Respect explicit multi-PR requests; otherwise split only at independently reviewable responsibility boundaries, never by size alone. Keep dependency edges acyclic and each stack linear, with an explicit cap on PR count (default 5; caller may override). If a required split cannot be represented safely within that cap, return `STATUS: blocked` rather than silently consolidating.
- Implement in topological order with one active writer isolated from unrelated work (worktree, checkout, or commit API). Bind each root PR to the frozen base SHA and each dependent PR to its verified parent commit, keeping each parent-relative diff scoped to its planned work.
- Publish only fresh branches with atomic create-if-absent ref creation; never overwrite or reuse an unexpected ref. Link verified native stacks via supported GitHub stack tooling when available; otherwise report a branch-based PR chain without claiming native linkage.
- On partial failure, preserve every verified created PR and return `stopped` with exact recovery state; never claim an incomplete stack is complete.

If a material decision is missing, return only:

```text
STATUS: blocked
QUESTION: <smallest missing material decision>
```

## PR description

Follow the repository's PR template and title convention when present; otherwise title the PR `type(scope): subject`. Review the actual final diff before writing so small changes are not omitted. Write self-contained, plain technical prose for an intelligent, low-context reader — lead with behavior and impact, use active voice and consistent terms, and cite concrete checks — under these headings (omit empty ones):

- `## Why`: goal and owning Issues.
- `## What changed`: behavior change, not a file list. For state-machine, lifecycle, protocol, or multi-component control-flow changes, you may include one concise Mermaid diagram (`stateDiagram-v2` or `flowchart`, <=20 arrows, domain labels rather than internal variables, no no-op self-loops, quoted labels with parentheses/brackets/colons); omit diagrams for straightforward fixes, refactors, or config changes.
- `## Stack`: for a dependent PR, its parent PR, position, and (for 2+ PR stacks) a small Mermaid `flowchart LR` of the verified dependency order.
- `## Verification`: real checks run with results, plus any skipped check and why.

End the body with the signature line.

## Result

Complete only after every planned PR is open with verified repo, base/head refs and SHAs, parent links, and passing QA, and the full PR set has been re-fetched and verified once.

Return `STATUS: complete | stopped | unsupported`, or the `STATUS: blocked` form above when a material decision is missing.

Close with a self-contained recap: Issues, target base SHA, mode, ordered PR list (URL, base/head refs and SHAs, parent, per-PR QA), and native-stack linkage status (plus top-level `PR` and `PR head SHA` in single-PR mode). On failure, include the blocker, verified partial PRs/refs, and safe recovery or required user decision.
