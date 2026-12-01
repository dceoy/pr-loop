# Merge conflicts

Read at procedure step 1 when the snapshot reports the PR as conflicting or a composing caller passes a propagation-failure trigger, before resolving it in step 2, and when verifying mergeability in step 4.

Capture GitHub's `mergeable` and `mergeStateStatus` with every live snapshot. `CONFLICTING` (or `DIRTY`) is a merge-conflict remediation target, distinct from feedback and CI failures; it needs no review comment or failed check to be actionable. Track the target, attempts, and outcome across subsequent heads and composed invocations, like CI remediation targets.

## Bounded mergeability check

Use this check for `pr-loop` entry, every triage snapshot, and post-resolution verification. Bind it to the exact base/head pair; a base or head change restarts it for the new pair.

- While `mergeable` is `UNKNOWN`, re-fetch at intervals of at least 30 seconds for at most 15 minutes per base/head pair (or tighter caller/runtime limits).
- `MERGEABLE` passes the conflict check, including alongside `mergeStateStatus` `BEHIND` or `BLOCKED`; report those readiness states separately.
- `CONFLICTING` is a merge-conflict remediation target (resolution procedure below).
- If the bound expires with mergeability still `UNKNOWN` or otherwise not affirmative, return `STATUS: stopped` and report the observed `mergeable` and `mergeStateStatus`. Never treat it as conflicting or conflict-free, and never record `MERGE_CONFLICT: resolved` without an affirmative `MERGEABLE` for the current base/head.

## Propagation-failure trigger

A composing caller may pass a propagation-failure trigger for a stacked PR whose stack sync/rebase failed: the updated parent SHA the PR must incorporate. While the trigger is unsatisfied, treat the PR as a merge-conflict remediation target even when GitHub reports `MERGEABLE`. If the parent SHA is not an ancestor of the live head, resolve it with the procedure below (merging the base that carries that parent SHA). If it already is (for example, the propagation push landed or another writer merged it) and the current base/head is `MERGEABLE` (a `CONFLICTING` pair enters the resolution procedure and its budget check regardless of trigger ancestry), do not enter the resolution procedure, check head-ref write access, or count an attempt: verify the parent-relative diff on the live head and run QA, continuing on that same head. On failure stop with `MERGE_CONFLICT: unresolved` and the reason. On success, once the bounded mergeability check returns `MERGEABLE` for that head, record `MERGE_CONFLICT: resolved` with `MERGE_CONFLICT_PRE_HEAD: none` (or the conflicting head, if triage observed one), `MERGE_CONFLICT_POST_HEAD` as the verified head, and the attempt count unchanged. The trigger is satisfied, and stops selecting the PR, once the parent SHA is verified as an ancestor of the published head, its parent-relative diff is verified, and QA passes. Do not report `MERGE_CONFLICT: none` or `STATUS: complete` for it before then.

## Resolution procedure

1. Revalidate the snapshot head and base SHAs. Check the remaining conflict-resolution budget first. If it is exhausted, do not start and do not check write access: any outstanding target that still requires a merge (a conflicting PR, or an unsatisfied propagation-failure trigger whose parent SHA is not an ancestor of the live head, even if GitHub reports `MERGEABLE`) is `MERGE_CONFLICT: abandoned` with `STATUS: stopped`, the attempt count preserved, and, for a trigger, the missing parent SHA reported only when it is not an ancestor of the live head (when it is, report the parent as incorporated and the current base/head as still `CONFLICTING`). Only when an attempt remains, confirm the authenticated writer can update the exact head repository and ref without force. If that access is unavailable, do not start: return `STATUS: stopped` with `MERGE_CONFLICT: unresolved`, report the permission reason, and do not count an attempt (no merge was started). Otherwise count one conflict-resolution attempt.
2. In an isolated checkout/worktree of the head branch at the snapshot head, **merge** the snapshot base SHA (not a moving ref). Never rebase, force-push a published PR branch, or modify the base branch.
3. Resolve each conflicted file with the smallest evidence-backed combination that preserves the intent of **both** sides, using the base and head diffs, linked Issue/PR intent, and tests as evidence. Regenerate generated files such as lockfiles only with the repository's declared tooling. Do not add unrelated changes.
4. Verify that no conflict markers or unmerged paths remain, review the merge diff against both parents, and run the repository's real QA exercising the combined change. Never weaken tests or gates to make the merge pass.
5. Commit the merge (two parents: snapshot head and base), revalidate state, publish with the expected-SHA conditional update, and read back the remote head. The new head invalidates prior reviews and prior CI verification of the old head.
6. Re-snapshot. Mark the target `resolved` only when the bounded mergeability check returns `MERGEABLE` for the published head and current base and any propagation-failure trigger is satisfied. If the base moved and the PR conflicts again, or a trigger's parent is still not incorporated, repeat within the budget; on exhaustion record `abandoned` as in step 1 with the reason.

## Externally cleared conflict

If a restart shows the conflict was cleared without a triage merge, either because another writer published a new head or because only the base changed (for example, a maintainer reverted the conflicting base change), and the bounded mergeability check returns `MERGEABLE` for the current base/head, record `MERGE_CONFLICT: resolved` with `MERGE_CONFLICT_PRE_HEAD` as the conflicting head triage observed and `MERGE_CONFLICT_POST_HEAD` as the head triage verified. For a base-only change both fields equal the unchanged head; report the base transition (observed conflicting base SHA to verified base SHA). Report who published the new head or base when known. Do not count an attempt for a merge triage did not start, and preserve attempts already started. Any base or head change invalidates prior reviews, so the new base/head pair must be reviewed.

## Fail closed

Binary, modify/delete, and rename conflicts are unconditional aborts with `unresolved`, regardless of available evidence. For other conflict types, also stop with `unresolved` when resolution would need a semantic or material decision, when evidence is insufficient to establish the correct combined content of any conflicted file, or when QA on the merge fails without an in-scope fix. Abort the in-progress merge (`git merge --abort`), discard the isolated checkout, publish nothing, and leave the remote branch untouched. Never resolve by taking one side wholesale (`--ours`/`--theirs`). Report the conflicted file list, each file's conflict type, the reason, and the attempts used.

Unlike an abandoned CI target, a merge-conflict outcome of `unresolved` or `abandoned` is a completion blocker: a conflicting PR is never reported as reconciled.
