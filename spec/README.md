# pr-loop protocol model

`PrLoop.tla` is a small TLA+ model of one `pr-loop` run on a single PR, checked with TLC in CI. It is a development asset: it is not part of the distributed skill package and is not a `local-qa` requirement.

## What it models

- Variables: live `head`, `base`, and `feedback`; `reviewedPair`, `feedbackSnapshot`, `phase`, `rounds`, plus the bookkeeping the procedure needs (`pinned` frozen/expected pair, `entry` triage-first pass, `finalDone`, `restarts`, `passes`, active `writers`, and the environment budget `envEvents`).
- SHAs are version counters. Human pushes, parent (base) updates, and published bot/human feedback are nondeterministic environment actions, bounded by `MaxEnvEvents` and disabled once the run is terminal (later feedback is next-run work).
- `pr-loop`'s own mutations (publishing a review, pushing a triage fix, propagating a stack rebase) have begin and end steps so the environment can interleave. The triage-fix and propagation end steps reject a moved pair, standing in for expected-SHA updates. The review end step (`ReviewPublish`) deliberately does not: it publishes against the frozen pair even when the live PR has moved, and reconciliation then rejects the stale review.
- Bounds come from `skills/pr-loop/SKILL.md`: 3 review rounds, 9 triage restarts, and 3 final passes (`MaxRounds`, `MaxRestarts`, `MaxPasses`). `MaxEnvEvents` is a TLC exploration budget, not a prose bound.

## Checked properties

| Name                       | Guarantee                                                                                                     |
| -------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `SuccessReviewedFinalPair` | Final-head/base review: `success` implies `reviewedPair = <<base, head>>` and the final feedback was triaged. |
| `SingleWriter`             | Single writer: at most one `pr-loop` mutation is active.                                                      |
| `WithinBounds`             | Review rounds, triage restarts, and final passes never exceed their bounds.                                   |
| `Termination`              | Every run ends in `success`, `stopped`, or `unsupported` (under weak fairness of the loop).                   |

Frozen-head review is structural: a published review may name a historical pair, and the model's guarantee is only that `success` requires a review of the final live pair, not that every published review matches the live head. The initial-triage exception (`awaiting_re_review` on the triage-first pass) and stack re-review invalidation are both modelled, so TLC checks that they hold together.

## Prose ↔ model correspondence

Step numbers refer to `skills/pr-loop/SKILL.md` "Procedure"; guarantees refer to the README "Core guarantees".

| Prose                                                                    | TLA+ action / property                                                | Notes and out of scope                                                                                                                 |
| ------------------------------------------------------------------------ | --------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| Step 2: entry phase from published feedback                              | `Init` (`entry`, initial `phase`)                                     | Pending reviews and review requests are not modelled.                                                                                  |
| Step 3: freeze the pair and run `pr-review`                              | `ReviewFreeze`, `ReviewPublish`                                       | `ReviewPublish` publishes against the frozen pair, possibly a historical head; the "unchanged after publication" check is `Reconcile`. |
| Step 3: reuse an exact-pair review                                       | `ReviewReuse`                                                         | Costs no round. Author/provenance verification is out of scope.                                                                        |
| Step 4: live-head triage, stale prepared actions                         | `TriageComplete`, `TriageFixBegin`, `TriageFixEnd`                    | A rejected stale fix costs a restart. CI remediation is out of scope.                                                                  |
| Step 4: initial-triage exception (`awaiting_re_review`)                  | `TriageAwaitingReReview`                                              | Proceeds to review only while `entry` is true; any later occurrence stops. Not a completion.                                           |
| Step 4: after entry triage, apply step 3                                 | `entry` in `TriageComplete`, `TriageFixEnd`, `TriageAwaitingReReview` |                                                                                                                                        |
| Step 4 and "Bounds and stopping": stop / `unsupported`                   | `TriageBlocked`, `TriageUnsupported`                                  | Which feedback is actionable is abstracted away.                                                                                       |
| Step 5: reconcile                                                        | `Reconcile`                                                           | Head moved: re-review. Feedback only: triage again (a restart).                                                                        |
| Step 6: propagate stack changes                                          | `PropagateBegin`, `PropagateEnd`                                      | Single PR only: a parent move rebases this PR. Descendant ordering and multi-PR graphs are out of scope.                               |
| Step 7: final pass                                                       | `FinalPass`, `finalDone`                                              | Final CI refresh is out of scope.                                                                                                      |
| "Bounds and stopping"                                                    | `MaxRounds`, `MaxRestarts`, `MaxPasses`; `WithinBounds`               | `MaxPasses` bounds final passes, the single-PR stand-in for graph passes. CI fix/push cycles and wait minutes are out of scope.        |
| "Result" statuses                                                        | `Terminal`; `Termination`                                             | Reported fields are out of scope.                                                                                                      |
| Single writer                                                            | `SingleWriter` (`BeginMutation`)                                      | Other repository writers are environment actions.                                                                                      |
| Frozen-head review                                                       | `ReviewPublish` (structural)                                          |                                                                                                                                        |
| Live-head triage                                                         | `TriageFixEnd`                                                        |                                                                                                                                        |
| Final-head/base review                                                   | `SuccessReviewedFinalPair`                                            |                                                                                                                                        |
| Fail closed                                                              | `stopped` / `unsupported` transitions                                 | QA and publication failures are folded into `TriageBlocked`.                                                                           |
| No third-party wait                                                      | `Env` disabled once terminal                                          | Waiting itself is not modelled.                                                                                                        |
| Other guarantees (exact base, recovery, CI remediation, merge readiness) | Not modelled                                                          | `pr-review` and `pr-feedback-triage` internals are single steps.                                                                       |

## Keeping the model in sync

The model is hand-written, so two checks guard against drift:

- `check-consistency.py` (CI `docs-consistency-lint`) fails when `MaxRounds`, `MaxRestarts`, or `MaxPasses` in `PrLoop.cfg` differs from the prose bound, or when `Terminal` in `PrLoop.tla` differs from the `pr-loop` Result statuses. `MaxEnvEvents` is excluded.
- `check-model-impact.py` (CI `model-impact-declaration`) fails a PR that changes `skills/pr-loop/SKILL.md`, `skills/pr-review/`, `skills/pr-feedback-triage/`, `README.md`, or `spec/` unless its description has a line such as:

```text
Model-Impact: updated — <prose rule> ↔ <TLA+ action / property>
Model-Impact: none — <concrete reason the other side is unaffected>
```

Use the table above to name both sides, and update it when the correspondence changes. The check re-runs when the PR description is edited.

## Out of scope

GitHub API race semantics (ETags, expected-SHA updates), multi-PR graphs, CI remediation, and review reuse provenance are abstracted away.

## Running locally

With Java 11 or later and the pinned [`tla2tools.jar`](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4) (the version used by CI):

```sh
cd spec
java -cp /path/to/tla2tools.jar tlc2.TLC -workers auto -cleanup PrLoop.tla
```
