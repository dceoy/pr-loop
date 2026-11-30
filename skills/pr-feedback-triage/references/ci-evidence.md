# CI evidence

Read at procedure step 1 and at every later live snapshot or CI refresh.

At every live snapshot, inspect paginated Actions check runs and external commit-status contexts for the exact head and, when exposed, the current GitHub test-merge SHA (`merge_commit_sha` / `refs/pull/<number>/merge`). Validate that merge commit's ordered parents are precisely the captured base and head; re-fetch the PR and merge ref to confirm the association remains current. Discard stale/unverifiable merge evidence and report exposed but unvalidated merge coverage as `unknown`. An absent merge target never means CI passed. Follow [GitHub required-check guidance](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks).

For each validated target, select the latest attempt per check/context, preserve its target SHA, identifier and URL, and inspect accessible failed job/step logs. Use the test-merge target for the effective `CI_STATUS` when it has applicable results; otherwise use the head. Keep head results separate and assess actionable failures on both validated targets. Do not infer passing from missing checks or logs.

Maintain a private ledger of assessed failures, including unfixable ones, keyed by PR head/base/merge association, actual CI target SHA, and check run ID/attempt or external context/ID. Keep history, attempted fixes, and CI remediation budget across composed invocations; return the final evidence/report, not this ledger. A new base or merge association invalidates prepared CI actions even when the head is unchanged. A CI status change alone consumes no snapshot restart.

- Classify latest results: `failure`, `timed_out`, `action_required`, `startup_failure` (checks), or `failure`/`error` (statuses) => `failed`; queued/running or status `pending` => `pending`; check `success`/`skipped`/`neutral` or status `success` => `passed`; cancelled/stale/missing/unrecognized/inaccessible => `unknown`. An entirely skipped workflow with a missing check is not observed success.
- Aggregate `failed > pending > unknown > passed`; no applicable results, unreadable evidence, or unvalidated exposed merge coverage means `unknown`. `passed` applies only when **all observed applicable results** on the effective target passed. None of these observations establishes branch-protection or merge readiness.
