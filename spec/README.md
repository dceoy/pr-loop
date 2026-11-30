# pr-loop protocol model

`PrLoop.tla` is a small TLA+ model of one `pr-loop` run on a single PR, checked with TLC in CI. It is a development asset: it is not part of the distributed skill package and is not a `local-qa` requirement.

## What it models

- Variables: live `head`, `base`, and `feedback`; `reviewedPair`, `feedbackSnapshot`, `phase`, `rounds`, plus the bookkeeping the procedure needs (`pinned` frozen/expected pair, `entry` triage-first pass, `finalDone`, `restarts`, `passes`, active `writers`, and the environment budget `envEvents`).
- SHAs are version counters. Human pushes, parent (base) updates, and published bot/human feedback are nondeterministic environment actions, bounded by `MaxEnvEvents` and disabled once the run is terminal (later feedback is next-run work).
- `pr-loop`'s own mutations (publishing a review, pushing a triage fix, propagating a stack rebase) have begin and end steps so the environment can interleave; the end step rejects a moved pair, standing in for expected-SHA updates.
- Bounds come from `skills/pr-loop/SKILL.md`: 3 review rounds, 9 triage restarts, and 3 final passes.

## Checked properties

| Name                       | Guarantee                                                                                                     |
| -------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `SuccessReviewedFinalPair` | Final-head/base review: `success` implies `reviewedPair = <<base, head>>` and the final feedback was triaged. |
| `SingleWriter`             | Single writer: at most one `pr-loop` mutation is active.                                                      |
| `WithinBounds`             | Review rounds, triage restarts, and final passes never exceed their bounds.                                   |
| `Termination`              | Every run ends in `success`, `stopped`, or `unsupported` (under weak fairness of the loop).                   |

Frozen-head review is structural: a review is published against the pair frozen when it started, even if the live PR moved meanwhile, and reconciliation must then catch the stale pair. The initial-triage exception (`awaiting_re_review` on the triage-first pass) and stack re-review invalidation are both modelled, so TLC checks that they hold together.

## Out of scope

GitHub API race semantics (ETags, expected-SHA updates), multi-PR graphs, CI remediation, and review reuse provenance are abstracted away. The model is hand-written: when `skills/pr-loop/SKILL.md` or the README "Core guarantees" change, update it in the same PR, or it gives false confidence.

## Running locally

With Java 11 or later and the pinned [`tla2tools.jar`](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4) (the version used by CI):

```sh
cd spec
java -cp /path/to/tla2tools.jar tlc2.TLC -workers auto -cleanup PrLoop.tla
```
