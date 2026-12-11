# Merge conflicts

Capture `mergeable` and `mergeStateStatus` at every snapshot. `CONFLICTING` (or `DIRTY`) is a merge-conflict remediation target even without feedback or CI failures; track target, attempts, and outcome across heads and composed invocations.

## Bounded mergeability check

Run this check for `pr-loop` entry, every triage snapshot, and post-resolution verification, bound to the exact base/head pair (any base or head change restarts it):

- While `mergeable` is `UNKNOWN`, re-fetch at intervals of at least 30 seconds for at most 15 minutes per base/head pair (or tighter caller/runtime limits).
- `MERGEABLE` passes the conflict check (report `BEHIND`/`BLOCKED` readiness separately); `CONFLICTING` triggers resolution below.
- If the bound expires without an affirmative result, return `STATUS: stopped` with the observed `mergeable` and `mergeStateStatus`. Never assume conflict-free or record `MERGE_CONFLICT: resolved` without an affirmative `MERGEABLE` for the current base/head.

## Propagation-failure trigger

A composing caller may pass a propagation-failure trigger naming an updated parent SHA after a failed stack sync/rebase. While unsatisfied, treat the PR as a merge-conflict target even if GitHub reports `MERGEABLE`:

- If the parent SHA is **not** an ancestor of the live head, resolve via the procedure below (merging the base carrying that parent).
- If it **already is** an ancestor and the live base/head is `MERGEABLE` (a `CONFLICTING` pair still enters resolution and its budget check), do not start a merge, check write access, or count an attempt: verify the parent-relative diff and run QA on the live head. Stop with `MERGE_CONFLICT: unresolved` on failure; on success, once `MERGEABLE` is confirmed, record `MERGE_CONFLICT: resolved`, `MERGE_CONFLICT_PRE_HEAD: none` (or any observed conflicting head), `MERGE_CONFLICT_POST_HEAD` as the verified head, and unchanged attempts.

The trigger is satisfied once the parent SHA is a verified ancestor of the published head with verified parent-relative diff and passing QA; never report `MERGE_CONFLICT: none` or `STATUS: complete` before then.

## Resolution procedure

1. Revalidate snapshot head/base SHAs and check the remaining attempt budget first. If exhausted while a target still needs a merge (conflicting PR or unsatisfied trigger whose parent is not an ancestor), do not start or check write access: return `STATUS: stopped` with `MERGE_CONFLICT: abandoned`, preserved attempts, and (when not an ancestor) the missing parent SHA (if already an ancestor, report it incorporated and base/head still `CONFLICTING`). Otherwise confirm non-force write access to the head ref; if unavailable, stop with `MERGE_CONFLICT: unresolved`, report the permission reason, and count no attempt. Once access is confirmed, count one attempt.
2. In an isolated checkout/worktree at the snapshot head, merge the snapshot base SHA (never a moving ref, never rebase/force-push a published PR branch, and never modify the base branch).
3. Resolve each conflict with the smallest evidence-backed combination preserving both sides' intent (using diffs, linked Issues/PRs, and tests). Regenerate lockfiles/generated files only with repo-declared tooling; add no unrelated changes.
4. Confirm no conflict markers or unmerged paths remain, inspect the merge diff against both parents, and run real QA on the combined change without weakening tests or gates.
5. Commit the two-parent merge, revalidate state, push with expected-SHA conditional update, and read back the remote head (invalidating prior reviews and CI verification).
6. Re-snapshot. Record `MERGE_CONFLICT: resolved` only when the bounded mergeability check returns `MERGEABLE` for the published head/current base and any trigger is satisfied; if still conflicting or missing the trigger parent, repeat within budget or record `abandoned` per step 1.

## Externally cleared conflict

If a restart shows the conflict cleared without a triage merge (another writer pushed a new head, or only the base changed) and the bounded check returns `MERGEABLE`, record `MERGE_CONFLICT: resolved`, `MERGE_CONFLICT_PRE_HEAD` as the observed conflicting head, `MERGE_CONFLICT_POST_HEAD` as the verified head (equal on a base-only change, reporting the base SHA transition and actor when known), without counting a new attempt. Prior reviews are invalidated so the new pair must be reviewed.

## Fail closed

Binary, modify/delete, and rename conflicts always abort with `unresolved`. Also abort with `unresolved` when resolution needs a semantic/material decision, evidence is insufficient for the combined content, or merge QA fails without an in-scope fix. Run `git merge --abort`, discard the isolated checkout, publish nothing, and report conflicted files, conflict types, reason, and attempts used. Never resolve via wholesale `--ours`/`--theirs`. Unlike an abandoned CI target, `MERGE_CONFLICT` of `unresolved` or `abandoned` blocks completion.
