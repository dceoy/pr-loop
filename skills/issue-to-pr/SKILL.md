---
name: issue-to-pr
description: Implement same-repository GitHub Issues into one or more reviewable PRs, using stacked PRs for dependent changes, then stop after publication is verified.
---

# Issue to PR

Implement one or more same-repository Issues as the smallest reviewable PR set. Use one PR by default, independent PRs for unrelated changes, and stacked PRs for dependent stages. Stop after creating and verifying all intended PRs; do not review or triage them.

For multi-PR plans, read and follow [references/multi-pr.md](references/multi-pr.md). If that required reference is inaccessible, return `STATUS: unsupported`.

## Signature

End each published top-level body (review body, triage reply, or PR description) with exactly one signature line, before any hidden markers:

```text
<sub>👾 Posted by <agent> · <model> · <skill></sub>
```

- `<agent>` is the coding-agent product executing the skill (Claude Code, Codex, or pi), taken only from runtime-provided identity.
- `<model>` is the model executing the publishing step, using its runtime-provided resolved model ID; optionally prefix it with a display name, for example `Claude Opus 5.5 (claude-opus-5-5)`. Never guess or hardcode it.
- If only an alias is known, write it with an `(alias)` suffix; never expand an alias into a version. If nothing is known, write `unknown`. Always include the line.
- The signature is an informational self-declaration, not authentication. Never use it for deduplication, detecting own comments, or review-reuse decisions; hidden markers remain the mechanism for those purposes.
- Do not add the signature to inline (line-level) review comments.
- In a PR body, replace Claude Code auto-attribution (🤖 Generated with ...) with the signature if present; never stack both.

## Working style

- Before planning, read what the task depends on even when the request does not point to it: repository instructions (`AGENTS.md`, `CLAUDE.md`, contributing guides), linked Issues, Issue comments, referenced PRs, and the code and tests around the change.
- Carry the work through to a verified PR. Do not pause to confirm a plan or ask a question you can answer from the repository; use `STATUS: blocked` only for a missing material decision.
- Implement what the Issues require. Add tests, docs, or refactors only when the Issue or repository conventions call for them; mention other ideas in the final report.
- Before committing, run a real check that exercises the change: the project's tests, type-checker, or build, or the changed command itself. A syntax-only check or a command that failed to start does not count. If only declared dependencies are missing, install them with the project's own package manager and lockfile, never with `sudo` or the system package manager. If no real check can run, name the check you skipped and why in the result.
- Give a one-line status before the first tool call and when the plan or PR mode is decided; keep later notes short and in the same message as the next tool call.

## Invariants

- Freeze the requested Issue set, repository instructions, target base branch, and exact base SHA before planning.
- Respect an explicit multi-PR request. Otherwise split only at independently reviewable responsibility boundaries, never solely by size. Dependency edges must be acyclic, and each stack must be linear.
- Plan and implement against that frozen snapshot. If an Issue changes materially before commit, discard stale work, refresh the snapshot, and plan again.
- Isolate implementation from unrelated work. Bind each root PR to the frozen target base SHA and each dependent PR to its verified parent commit.
  Choose the edit mechanism supported by the client (such as a worktree,
  checkout, or commit-based API). Keep at most one active writer and changes
  within the accepted plan.
- Before commit, verify the implementation/base binding, final diff, Issue requirements, and required QA.
- Publish only fresh branches, atomically creating each remote ref only if absent; never reuse or overwrite an unexpected ref. Verify every ref points to its intended commit.
- Open and verify every PR's repository, base ref/SHA, head ref/SHA, and parent relationship. Preserve the exact PR set on partial failure; never claim an incomplete stack is complete.

## Planning

A ready plan must be decision-complete: scope, affected interfaces, implementation decisions, constraints, and verification. Decide `single`, `independent`, `stacked`, or `mixed` before editing. For each planned PR, record the owning Issues, responsibility, branch, parent PR (if any), expected base, and QA. Require a topological order and an explicit cap on PR count (default 5; caller may override). If an explicit split cannot be represented safely within that bound, return `STATUS: blocked` (below) rather than silently consolidate it.

If one material decision is missing, return only:

```text
STATUS: blocked
QUESTION: <smallest missing material decision>
```

## Procedure

1. Resolve all requested Issues and confirm they belong to one repository.
2. Freeze the Issue/base snapshot; select the PR mode and produce a decision-complete plan with explicit dependency edges.
3. In dependency order, prepare an isolated implementation at the frozen target base (roots) or verified parent head (stack layers).
4. Implement each layer and run scoped QA; validate that its parent-relative diff contains only its planned work.
5. Re-fetch all Issues before each commit; if requirements changed materially, discard stale unpublished work and replan. Validate the diff and QA, then commit.
6. Create each fresh remote branch with create-if-absent semantics and verify the commit; publish the PR with the planned base and verify its live base/head state.
7. For native stacks, link the verified chain using supported GitHub stack tooling and verify its membership. Otherwise explicitly report a branch-based PR chain without claiming native stack metadata.
8. Re-fetch the complete PR set and dependencies; finish only when all planned PRs and edges are verified. On partial publication, return `stopped` with the verified created PRs and exact recovery state.

## Flow

```mermaid
flowchart TD
  A[Freeze Issues and base] --> B{Safe reviewable plan?}
  B -->|no| X[Stopped]
  B -->|yes| C[Select single, independent, stacked or mixed]
  C --> D[Implement next PR at verified parent]
  D --> E{Scoped QA, diff and Issue snapshot valid?}
  E -->|no| X
  E -->|yes| F[Create-only branch and verify PR base/head]
  F --> G{More planned PRs?}
  G -->|yes| D
  G -->|no| H[Verify complete PR set and stack relationships]
  H --> I{All verified?}
  I -->|no| X
  I -->|yes| J[Complete]
```

## PR description

Follow the repository's PR template and title convention when they exist; otherwise title the PR `type(scope): subject`. Write the body as a short briefing under these headings, dropping empty ones:

- `## Why`: the goal and the owning Issues.
- `## What changed`: the behavior change, not a file list.
- `## Stack`: for a dependent PR, its parent PR and position in the chain.
- `## Verification`: the real checks run and their results, and any check skipped with its reason.

End the body with the signature line.

## Result

Return `STATUS: complete | stopped | unsupported`, or the `STATUS: blocked` form above when a material decision is missing.

On success include the Issues, target base SHA, mode, ordered PR list (URL, base ref/SHA, head ref/SHA, parent, per-PR QA), and native-stack linkage status. In single-PR mode also report top-level `PR` and `PR head SHA` fields. On failure include the blocker, verified partial PRs/refs, and exact safe recovery or required user decision.
