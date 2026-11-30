# pr-loop protocol model

`PrLoop.tla` is a small TLA+ model of one `pr-loop` run on a single PR, checked with TLC in CI. It is a development asset: it is not part of the distributed skill package and is not a `local-qa` requirement.

## What it models

- Variables: live `head`, `base`, `feedback`, and `awaitingReReview` (an active `CHANGES_REQUESTED`); `reviewedPair`, `feedbackSnapshot`, `phase`, `rounds`, plus the bookkeeping the procedure needs (`pinned` frozen/expected pair, `pinnedFeedback` feedback version of a prepared triage fix, `entry` triage-first pass, `finalDone`, `restarts`, `passes`, per-kind counts of active mutation instances `active`, and the environment budget `envEvents`).
- SHAs are version counters. Human pushes, parent (base) updates, and published bot/human feedback are nondeterministic environment actions, bounded by `MaxEnvEvents` and disabled once the run is terminal (later feedback is next-run work). A newly published review may raise or lift `awaitingReReview`; no `pr-loop` step lifts it.
- Existing feedback at the first visit may include an active `CHANGES_REQUESTED` and a verified `pr-review` of the current pair, so the triage-first entry, the `awaiting_re_review` exception, and exact-pair review reuse are all explored.
- `pr-loop`'s own mutations (publishing a review, pushing a triage fix, propagating a stack rebase) have begin and end steps so the environment can interleave. The triage-fix end step pushes only if the head, the base, and the feedback version are still the ones the fix was prepared against; a moved parent is propagated and re-reviewed, and a moved head or new feedback costs a restart, in both cases without pushing or marking the new feedback as handled. The propagation end step stops on a moved pair. Together these stand in for expected-SHA updates. The review end step (`ReviewPublish`) deliberately publishes against the frozen pair even when the live PR has moved, then immediately compares the live pair: only an unchanged pair continues to triage, otherwise reconciliation propagates or re-reviews first.
- Bounds come from `skills/pr-loop/SKILL.md`: 3 review rounds, 9 triage restarts, and 3 final passes (`MaxRounds`, `MaxRestarts`, `MaxPasses`). `MaxEnvEvents` is a TLC exploration budget, not a prose bound.

TLC runs two configurations of the same spec. `PrLoop.cfg` uses the prose bounds; with only 3 environment events it cannot exhaust 9 restarts. `PrLoopBounds.cfg` uses bounds of 1 (rounds, restarts, final passes) so that every bound-exhaustion `stopped` branch is reached and checked against the same properties. Only `PrLoop.cfg` is compared with the prose bounds.

## Checked properties

| Name                          | Kind      | Guarantee                                                                                                                                                                                 |
| ----------------------------- | --------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SuccessReviewedFinalPair`    | invariant | Final-head/base review: `success` implies `reviewedPair = <<base, head>>` and the final feedback was triaged.                                                                             |
| `SuccessNotAwaitingReReview`  | invariant | `success` never leaves an active `CHANGES_REQUESTED` (`awaiting_re_review`) outstanding.                                                                                                  |
| `SingleWriter`                | invariant | Single writer: at most one `pr-loop` mutation instance is active, counting a second start of the same kind.                                                                               |
| `WithinBounds`                | invariant | Review rounds, triage restarts, and final passes never exceed their bounds.                                                                                                               |
| `Termination`                 | temporal  | Every run ends in `success`, `stopped`, or `unsupported` (under weak fairness of the loop).                                                                                               |
| `AwaitingReReviewPreserved`   | action    | Only a newly published review lifts `awaitingReReview`; the entry-pass exception keeps it.                                                                                                |
| `TriageResumesOnReviewedPair` | action    | Triage is entered from review or reconciliation only when the verified review matches the live pair.                                                                                      |
| `TriagePushesOnlyFreshFix`    | action    | A triage fix is pushed only when prepared against the live head, the verified parent, and the live feedback version; otherwise neither the head nor the handled feedback version changes. |

Frozen-head review is structural: a published review may name a historical pair, and the model's guarantee is only that `success` requires a review of the final live pair, not that every published review matches the live head. For the initial-triage exception, TLC checks that it preserves the approval blocker (`AwaitingReReviewPreserved`) and that no run reaches `success` while the blocker is active (`SuccessNotAwaitingReReview`); which feedback counts as the sole remaining blocker is abstracted away.

`SingleWriter` counts mutation instances, not writer kinds, so a missing begin guard is caught even when the same kind of mutation starts twice. It still checks only `pr-loop`'s own components; other repository writers are environment actions.

## Prose ↔ model correspondence

Step numbers refer to `skills/pr-loop/SKILL.md` "Procedure"; guarantees refer to the README "Core guarantees".

| Prose                                                                    | TLA+ action / property                                                              | Notes and out of scope                                                                                                                                 |
| ------------------------------------------------------------------------ | ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Step 2: entry phase from published feedback                              | `Init` (`entry`, initial `phase`, `awaitingReReview`, `reviewedPair`)               | Pending reviews and review requests are not modelled.                                                                                                  |
| Step 3: freeze the pair and run `pr-review`                              | `ReviewFreeze`, `ReviewPublish`                                                     | `ReviewPublish` publishes against the frozen pair, possibly a historical head, then checks the live pair before triage; `TriageResumesOnReviewedPair`. |
| Step 3: reuse an exact-pair review                                       | `ReviewReuse`                                                                       | Costs no round. Reached from an initial verified review of the current pair. Author/provenance verification is out of scope.                           |
| Step 4: live-head triage, stale prepared actions                         | `TriageComplete`, `TriageFixBegin`, `TriageFixEnd`; `TriagePushesOnlyFreshFix`      | The prepared fix pins base, head, and feedback version. A stale fix costs a restart. CI remediation is out of scope.                                   |
| Step 4: base check before triage and every triage mutation               | `TriageReady`, `TriageParentMoved`, `TriageFixEnd`                                  | A moved parent goes to reconciliation (propagate and re-review) without pushing.                                                                       |
| Step 4: initial-triage exception (`awaiting_re_review`)                  | `TriageAwaitingReReview`; `AwaitingReReviewPreserved`, `SuccessNotAwaitingReReview` | Proceeds to review only while `entry` is true and keeps the blocker; any later occurrence stops. Not a completion.                                     |
| Step 4: after entry triage, apply step 3                                 | `entry` in `TriageComplete`, `TriageFixEnd`, `TriageAwaitingReReview`               |                                                                                                                                                        |
| Step 4 and "Bounds and stopping": stop / `unsupported`                   | `TriageBlocked`, `TriageUnsupported`                                                | Which feedback is actionable is abstracted away.                                                                                                       |
| Step 5: reconcile                                                        | `Reconcile`                                                                         | Head moved: re-review. Feedback only (head unchanged): triage again (a restart). The two cases are disjoint.                                           |
| Step 6: propagate stack changes                                          | `PropagateBegin`, `PropagateEnd`                                                    | Single PR only: a parent move rebases this PR. Descendant ordering and multi-PR graphs are out of scope.                                               |
| Step 7: final pass                                                       | `FinalPass`, `finalDone`                                                            | Final CI refresh is out of scope.                                                                                                                      |
| "Bounds and stopping"                                                    | `MaxRounds`, `MaxRestarts`, `MaxPasses`; `WithinBounds`; `PrLoopBounds.cfg`         | `MaxPasses` bounds final passes, the single-PR stand-in for graph passes. CI fix/push cycles and wait minutes are out of scope.                        |
| "Result" statuses                                                        | `Terminal`; `Termination`                                                           | Reported fields are out of scope.                                                                                                                      |
| Single writer                                                            | `SingleWriter` (`BeginMutation`, `active`)                                          | Other repository writers are environment actions.                                                                                                      |
| Frozen-head review                                                       | `ReviewPublish` (structural)                                                        |                                                                                                                                                        |
| Live-head triage                                                         | `TriageFixEnd`; `TriagePushesOnlyFreshFix`                                          |                                                                                                                                                        |
| Final-head/base review                                                   | `SuccessReviewedFinalPair`                                                          |                                                                                                                                                        |
| Fail closed                                                              | `stopped` / `unsupported` transitions                                               | QA and publication failures are folded into `TriageBlocked`.                                                                                           |
| No third-party wait                                                      | `Env` disabled once terminal                                                        | Waiting itself is not modelled.                                                                                                                        |
| Other guarantees (exact base, recovery, CI remediation, merge readiness) | Not modelled                                                                        | `pr-review` and `pr-feedback-triage` internals are single steps.                                                                                       |

## Keeping the model in sync

The model is hand-written, so two checks guard against drift:

- `check-consistency.py` (CI `docs-consistency-lint`) fails when `MaxRounds`, `MaxRestarts`, or `MaxPasses` in `PrLoop.cfg` differs from the prose bound, or when the whole right-hand side of `Terminal` in `PrLoop.tla` is not a single set literal of exactly the `pr-loop` Result statuses. `MaxEnvEvents` and `PrLoopBounds.cfg` are excluded.
- `check-model-impact.py` (CI `model-impact-declaration`, for PRs into any base) fails a PR that changes `skills/pr-loop/SKILL.md`, `skills/pr-review/`, `skills/pr-feedback-triage/`, `README.md`, or `spec/` unless its description has exactly one line such as the following, outside code blocks and HTML comments:

```text
Model-Impact: updated — <prose rule> ↔ <TLA+ action / property>
Model-Impact: none — <concrete reason the other side is unaffected>
```

Use the table above to name both sides, and update it when the correspondence changes. The check re-runs when the PR description is edited. `check-model-impact.py --self-test` (run by `qa.sh` and CI) covers its parsing rules.

## Out of scope

GitHub API race semantics (ETags, expected-SHA updates), multi-PR graphs, CI remediation, and review reuse provenance are abstracted away.

## Running locally

With Java 11 or later and the pinned [`tla2tools.jar`](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4) (the version used by CI):

```sh
cd spec
java -cp /path/to/tla2tools.jar tlc2.TLC -workers auto -cleanup -config PrLoop.cfg PrLoop.tla
java -cp /path/to/tla2tools.jar tlc2.TLC -workers auto -cleanup -config PrLoopBounds.cfg PrLoop.tla
```
