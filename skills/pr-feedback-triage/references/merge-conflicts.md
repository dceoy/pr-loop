# Merge conflicts

Read at procedure step 1 when the snapshot reports the PR as conflicting, before resolving it in step 2, and when verifying mergeability in step 4.

Capture GitHub's `mergeable` and `mergeStateStatus` with every live snapshot. `CONFLICTING` (or `DIRTY`) is a merge-conflict remediation target, distinct from feedback and CI failures; it needs no review comment or failed check to be actionable. Re-fetch while mergeability is still being computed (`UNKNOWN`), within the per-head wait bound; a persistently unknown value is reported as such, never as conflicting or conflict-free. Track the target, attempts, and outcome across subsequent heads and composed invocations, like CI remediation targets.

## Resolution procedure

1. Revalidate the snapshot head and base SHAs and confirm the head branch can be updated without force (for example, a fork without maintainer edit access cannot). Count one conflict-resolution attempt; do not start once the budget is exhausted.
2. In an isolated checkout/worktree of the head branch at the snapshot head, **merge** the snapshot base SHA (not a moving ref). Never rebase, force-push a published PR branch, or modify the base branch.
3. Resolve each conflicted file with the smallest evidence-backed combination that preserves the intent of **both** sides, using the base and head diffs, linked Issue/PR intent, and tests as evidence. Regenerate generated files such as lockfiles only with the repository's declared tooling. Do not add unrelated changes.
4. Verify that no conflict markers or unmerged paths remain, review the merge diff against both parents, and run the repository's real QA exercising the combined change. Never weaken tests or gates to make the merge pass.
5. Commit the merge (two parents: snapshot head and base), revalidate state, publish with the expected-SHA conditional update, and read back the remote head. The new head invalidates prior reviews and prior CI verification of the old head.
6. Re-snapshot. Mark the target `resolved` only when GitHub no longer reports the PR as conflicting for the published head and current base. If the base moved and the PR conflicts again, repeat within the budget; on exhaustion record `abandoned` with the reason.

## Fail closed

Stop with `unresolved` when resolution would need a semantic or material decision, involves binary, modify/delete, or rename conflicts that cannot be resolved safely from evidence, when the correct combined content of any conflicted file cannot be established, or when QA on the merge fails without an in-scope fix. Abort the in-progress merge (`git merge --abort`), discard the isolated checkout, publish nothing, and leave the remote branch untouched. Never resolve by taking one side wholesale (`--ours`/`--theirs`). Report the conflicted file list, each file's conflict type, the reason, and the attempts used.

Unlike an abandoned CI target, a merge-conflict outcome of `unresolved` or `abandoned` is a completion blocker: a conflicting PR is never reported as reconciled.
