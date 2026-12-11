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

- Read what the task depends on even when the request does not point to it: repository instructions (`AGENTS.md`, `CLAUDE.md`, contributing guides), linked Issues and their comments, referenced PRs, and the code and tests around the change.
- Carry the work through to verified PRs without pausing to confirm a plan or to ask what the repository answers; use `STATUS: blocked` only for a missing material decision.
- Implement what the Issues require. Add tests, docs, or refactors only when the Issue or repository conventions call for them; mention other ideas in the final report. Avoid narrating comments and workaround comments that paper over fixable defects; fix the root cause or express invariants in code, types, or tests.
- For bug-fix Issues, write or run a failing regression test that reproduces the defect before applying the fix, then confirm it passes afterward (when the repository has a runnable test harness).
- Before committing, run a real check that exercises the change: the project's tests, type-checker, or build, or the changed command itself. A syntax-only check or a command that failed to start does not count. If only declared dependencies are missing, install them with the project's own package manager and lockfile, never with `sudo` or the system package manager. If no real check can run, name the skipped check and why in the result.

## Invariants

- Freeze the requested Issue set (which must belong to one repository), repository instructions, target base branch, and exact base SHA before planning, and plan against that snapshot. Re-fetch the Issues before each commit; if one changed materially, discard stale unpublished work and replan.
- Respect an explicit multi-PR request. Otherwise split only at independently reviewable responsibility boundaries, never solely by size. Dependency edges must be acyclic, and each stack must be linear.
- Implement in dependency order with at most one active writer, isolated from unrelated work by whatever edit mechanism the client supports (worktree, checkout, or commit-based API). Bind each root PR to the frozen target base SHA and each dependent PR to its verified parent commit, and keep each parent-relative diff to its planned work.
- Publish only fresh branches, atomically creating each remote ref only if absent; never reuse or overwrite an unexpected ref.
- Preserve the exact PR set on partial failure; never claim an incomplete stack is complete.

## Planning

A ready plan must be decision-complete: scope, affected interfaces, implementation decisions, constraints, and verification. For changes crossing module boundaries or splitting into multiple PRs, compare concrete design options (types/signatures, module boundaries, state ownership) before editing and record the chosen boundary. Decide `single`, `independent`, `stacked`, or `mixed` before editing. For each planned PR, record the owning Issues, responsibility, branch, parent PR (if any), expected base, and QA. Require a topological order and an explicit cap on PR count (default 5; caller may override). If an explicit split cannot be represented safely within that bound, return `STATUS: blocked` (below) rather than silently consolidate it.

If one material decision is missing, return only:

```text
STATUS: blocked
QUESTION: <smallest missing material decision>
```

For native stacks, link the verified chain using supported GitHub stack tooling and verify its membership; otherwise report a branch-based PR chain without claiming native stack metadata.

## Completion

Finish when every planned PR is open with its verified repository, base ref/SHA, head ref/SHA, parent relationship, and passing QA, and the complete PR set and its edges have been re-fetched and verified once. On partial publication, return `stopped` with the verified created PRs and exact recovery state.

## PR description

Follow the repository's PR template and title convention when they exist; otherwise title the PR `type(scope): subject`. Write in plain, direct technical prose—lead with behavior and impact and cite concrete checks and conditions—under these headings, dropping empty ones:

- `## Why`: the goal and the owning Issues.
- `## What changed`: the behavior change, not a file list. When the PR changes a state machine, lifecycle, protocol, or multi-component control flow, you may add one concise Mermaid diagram (`stateDiagram-v2` or `flowchart`, <=20 arrows, domain/operator labels instead of internal variable names, omitting no-op self-loops, quoting labels with parentheses, brackets, or colons); omit diagrams for straightforward fixes, refactors, or config changes.
- `## Stack`: for a dependent PR, its parent PR, position in the chain, and (for stacks of 2+ PRs) a small deterministic Mermaid `flowchart LR` of the verified PR dependency order.
- `## Verification`: the real checks run and their results, and any check skipped with its reason.

End the body with the signature line.

## Result

Return `STATUS: complete | stopped | unsupported`, or the `STATUS: blocked` form above when a material decision is missing.

On success include the Issues, target base SHA, mode, ordered PR list (URL, base ref/SHA, head ref/SHA, parent, per-PR QA), and native-stack linkage status. In single-PR mode also report top-level `PR` and `PR head SHA` fields. On failure include the blocker, verified partial PRs/refs, and exact safe recovery or required user decision.
