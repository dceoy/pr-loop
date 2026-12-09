---
name: pr-loop
description: Implement GitHub Issues into reviewed single, independent or stacked PRs, or review and triage existing PRs until all final snapshots are reconciled.
---

# PR Loop

Compose [`issue-to-pr`](../issue-to-pr/SKILL.md), [`pr-review`](../pr-review/SKILL.md), and [`pr-feedback-triage`](../pr-feedback-triage/SKILL.md). Each skill owns its standalone mechanics and safety checks; do not duplicate its review, feedback, or CI assessment. Delegated skills sign their own publications with the agent and model that execute the publishing step. Work bottom-up through dependent PRs and separately through independent PRs.

Keep an explicit PR dependency graph, entry phase (`review` or `triage`), and phase (`review`, `triage`, `reconcile`, `done`) per PR. State the start mode and identifiers before the first tool call; report the verified graph and phase/restart changes as work proceeds. Run every required phase without asking for intermediate confirmation. Do not add unrelated changes, merge PRs, clear reviewer state, or wait for third-party reviews or unrelated CI. Delegated triage may wait only for checks selected for remediation after publishing a fix.

## Procedure

1. **Resolve graph.** For Issues, run `issue-to-pr` on the complete Issue set and require its verified `STATUS: complete` PR graph. For an existing PR, process only that PR unless a requested stack's membership is verified.
2. **Choose entry phase.** On each PR's first visit, read all pages of submitted reviews and inline review comments. Run triage's [bounded mergeability check](../pr-feedback-triage/references/merge-conflicts.md#bounded-mergeability-check); if it expires without an affirmative result, return `stopped` reporting the observed `mergeable`/`mergeStateStatus`. If any published review or inline feedback exists (including on older heads), or the check reports `CONFLICTING`, start at step 4 (**Triage**); otherwise start at step 3 (**Review**). Pending reviews and review requests do not count. Make this choice only once per PR; subsequent restarts follow reconciliation, not the entry check.
3. **Review.** In dependency order, freeze each PR's base ref/SHA, head SHA, and published feedback. Reuse a published `pr-review` only after independently verifying its trusted author and execution provenance, then matching its persisted `COMMENT` review, commit-bound head SHA, run marker, and explicit reviewed-base SHA marker to the frozen pair. Establish trusted author identity from authenticated runtime or verified workflow metadata, never from user-controlled PR text or markers; for workflow-produced reviews verify the corresponding successful review run for that PR and snapshot. GitHub reviews without trustworthy provenance or exact-pair evidence cannot be reused. Otherwise run `pr-review` with publication enabled. When the runtime provides an isolated subagent or fresh session, launch `pr-review` there and pass only the PR URL and the frozen base/head SHA pair, not implementation-time reasoning, plans, or triage notes; when isolation is unavailable, run it in the current context and record `review_isolation: none` for that PR. Require `STATUS: reviewed`, `REVIEWED_HEAD` equal to the frozen head, and an unchanged live base/head after publication. Reused reviews do not consume a review round. The published feedback frozen here includes any triage dispute reply; the review round must adjudicate each recorded dispute explicitly instead of re-raising its finding unchanged.
4. **Triage.** Run `pr-feedback-triage` on the live PR, including completed head and validated test-merge CI failures and merge conflicts; a conflicting PR, or one carrying a propagation-failure trigger from step 6, is triaged even without feedback or CI failures. Require `STATUS: complete`, including terminal outcomes for all selected CI-remediation targets, except on the initial triage-first pass: `STATUS: stopped` may proceed to step 3 only if `awaiting_re_review` is the sole remaining blocker and every fix, reply, resolution, required QA, completed CI failure assessment, and selected-CI verification/abandonment is verified. Preserve that approval blocker; never treat the exception as completion or bypass a later triage stop. Retain the final head, feedback snapshot, and CI report (including per-target remediation outcomes), not the private CI assessment ledger. For dependent PRs, verify the base SHA before triage and again before every triage mutation; if its parent moved, propagate and re-review. If a pre-mutation base check is unavailable, return `unsupported`. After entry triage, apply step 3 to its resulting live base/head, reusing a verified exact-pair review when available; then run normal triage and reconciliation. Keep triage's history and budgets across all invocations.
5. **Reconcile.** Re-fetch base/head and all feedback. If either SHA moved (including a triage merge-conflict resolution), invalidate the review, propagate affected stack changes (step 6), and review again. If only feedback changed, triage again — but first apply the convergence circuit breaker below to the latest review round's new findings, and do not start the fix round it forbids. Otherwise require the latest reviewed base/head to equal the stable triage snapshot.
6. **Propagate stack changes.** After a lower layer's head changes, update descendants in order via a supported safe stack sync/rebase or explicit expected-SHA updates. Recheck each descendant's base/head, parent-relative diff, and QA; invalidate its previous review. Never silently force-push. If propagation into a descendant conflicts or otherwise fails, abort the in-progress sync cleanly and pass triage a propagation-failure trigger naming the updated parent SHA, independently of GitHub's conflict flag. Triage handles that PR under its [propagation-failure trigger](../pr-feedback-triage/references/merge-conflicts.md#propagation-failure-trigger) rules and persisted budget and, even if the descendant reports `MERGEABLE`, must not report `MERGE_CONFLICT: none` or success for it until the updated parent is verified incorporated into the published descendant head and its parent-relative diff and QA pass. Stop only when that procedure fails closed or is exhausted, on unexpected heads, or when safe propagation is unavailable.
7. **Final pass.** Re-fetch the entire graph. For each stable reviewed base/head pair, invoke triage once more to refresh final feedback, mergeability, and CI assessment, and verify or explicitly abandon any affected selected checks on the final head under its existing history and remediation budget, then repeat step 5. Restart at the first invalidated PR when needed, within the bounds below. Complete only after all graph edges, review snapshots, final feedback, and assessed completed CI failures reconcile, every final pair passes the bounded mergeability check with `MERGEABLE`, and no propagation-failure trigger remains unsatisfied.

Do not poll requested reviews or unrelated pending/running checks. Delegated `pr-feedback-triage` polls only selected checks following a published CI fix, within its per-head verification bound. Triage published feedback, including comments on old heads, against the latest head. Treat feedback arriving after the final snapshot as next-run work. CI changes alone do not require re-review; new head/base or feedback does. A completed CI failure or a conflicting PR is a triage remediation candidate, not merely a merge-readiness warning.

## Flow

```mermaid
flowchart TD
  S{Start} -->|Issues| I[Create verified PR graph]
  S -->|Existing PR| A[Single PR or verified requested stack]
  I --> A
  A --> B[Next PR in dependency order]
  B --> Q{First visit with published review feedback or conflicts?}
  Q -->|yes, or conflicting| T[Initial feedback, CI, and conflict triage]
  Q -->|no or revisit| C{Exact base/head review verified?}
  T -->|complete or only awaiting re-review| C
  T -->|other blocker| X[Stopped]
  C -->|no| R[Review frozen base/head]
  C -->|yes| D[Feedback, CI, and conflict triage]
  R --> D
  D -->|complete| E{Head and base stable?}
  D -->|stopped| X
  E -->|no| F{Stack propagation needed?}
  F -->|yes| G[Safely propagate and invalidate descendants]
  G -->|clean| B
  G -->|conflict or failure: propagation-failure trigger| D
  F -->|no| C
  E -->|yes| K{Feedback stable?}
  K -->|no| D
  K -->|yes| H{More PRs?}
  H -->|yes| B
  H -->|no| V[Final graph validation; invoke triage for CI refresh]
  V --> J{Graph and final triage snapshots reconciled?}
  J -->|no, within bounds| B
  J -->|no, exhausted or breaker| X[Stopped]
  J -->|yes| Y[Success]
```

## Bounds and stopping

Caller/runtime limits override these independent defaults:

- Reviews: at most **3 rounds per PR**, including reviews invalidated by base changes.
- Triage: at most **9 state-change restarts per PR**, retained across invocations; triage separately owns **3 CI-related fix/push cycles per PR** across the overall run, **15 minutes of selected-CI verification per published fix/head**, **15 minutes of `UNKNOWN` mergeability re-fetching per base/head pair**, and **3 conflict-resolution attempts per PR** (or tighter runtime bounds).
- Multi-PR graph reconciliation: at most **3 full-graph passes**, including passes after propagation.
- Convergence circuit breaker: after each review round, classify that round's **new** findings as pre-existing at the base, fix-introduced (created by an intervening fix commit of this PR), or theoretical (below the `pr-review` materiality floor), using the classification the review states. If the findings that would start another fix round are exclusively theoretical or fix-introduced, do not start that round: stop and escalate to the owner with an approve-point assessment. The same escalation applies when the review-round cap above is reached with blocking findings still open.

Stop when a required phase cannot complete, a review/state-change/graph-reconciliation bound is exhausted, a remote state change cannot be reconciled safely, feedback remains actionable, or an active `CHANGES_REQUESTED` review persists. On a circuit-breaker stop or round-cap exhaustion, the stop report carries an approve-point assessment for the owner: the earliest reviewed head at which approving was defensible (or that no approve point has been reached), the residual risk approving the current head would accept — the theoretical and fix-introduced items left open, with their triggering assumptions — and any pre-existing blocking defect that still prevents approval. Escalation reports to the owner and decides nothing: it is not an approval, does not dismiss or supersede any review, and leaves the merge decision to the owner. A triage `MERGE_CONFLICT` of `unresolved` or `abandoned`, or mergeability still unknown or not affirmative after its bound, stops the run. Exhausting a CI fix/wait bound instead ends affected selected targets as `abandoned` with explicit reasons, not a stop condition by itself. Return `unsupported` when a mandatory capability or finite bound is unavailable. Open PRs and unselected pending/failed/unknown CI alone do not preclude successful reconciliation. Selected CI must have a terminal `verified_passed` or explicitly `abandoned` outcome, and abandonment must be reported. Success does not imply all CI passed, merge readiness, closed Issues, or permission to merge.

## Result

Return `success | stopped | unsupported` and the mode, ordered Issue/PR graph, each PR's entry phase, per-PR reviewed base/head SHAs, review rounds, `review_isolation` (`isolated`, or `none` if any of its reviews ran without isolation), final triage heads/restarts, propagation attempts, feedback blockers, CI status, selected-check verification/abandonment outcomes and evidence URLs, CI fix counts, merge-conflict outcome (`MERGE_CONFLICT`, pre/post heads, attempts, and conflicted files when not resolved), and outstanding branch-protection, mergeability, deployment, and acceptance requirements. On a circuit-breaker or round-cap stop, also report the per-round classification of new findings (pre-existing, fix-introduced, theoretical) and the approve-point assessment. For a single-PR run, also report the PR, its final reviewed head, and its final triage head as top-level fields. Use triage's final CI observation boundary rather than maintaining a second CI ledger.
