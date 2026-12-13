# Multi-PR planning and publication

Use this reference only when `task-to-pr` needs more than one PR; single-PR runs stay unchanged.

## Planning

- Honor requested PR boundaries/order and inspect named existing PRs rather than creating duplicates.
- Root independent PRs (unrelated responsibilities) at the same frozen trunk SHA. Form linear same-repository stacks (`main <- model <- API <- integration`) for dependent changes, with no fan-out inside a stack (use separate stacks or mixed graphs instead).
- When partitioning existing local changes into multiple PRs, verify that every planned slice compiles, passes QA, and stands on its own without pulling in unmerged successor edits or unrelated dirty files.
- Default to at most 5 PRs unless the caller sets another finite limit. If a required split cannot be represented safely, return `blocked` rather than silently combining it.
- Ensure each layer owns a clean module boundary, builds and is reviewable without unmerged successors, and distinguishes parent-relative diffs from cumulative stack changes.

## Publication

1. Implement or stage serially in topological order; before publishing each PR, refresh the target base, expected parent heads, and in `issues` mode the Issues with their linked-PR/assignee/comment-claim check (replan if an external move or material Issue change invalidates the layer). Sequence each layer's commits as verifiable units and verify QA on that exact candidate commit — never attribute tests from another commit to the candidate.
2. Publish each commit via atomic create-if-absent remote ref creation and verify the exact remote SHA. A preflight absence check is not atomic; do not substitute force-push or implicit stack-command pushes such as `gh stack submit --auto --open` when they violate create-only/expected-SHA guarantees.
3. Create each PR ready (non-draft unless draft was explicitly requested) and re-fetch it, verifying repo, ready/draft state, exact base/head refs and SHAs, planned scope, Issue coverage with the `Fixes`/`Refs` rule (in `issues` mode), and parent relation.
4. For GitHub-native stacks, after refreshing and verifying every base/head pair, submit verified PR numbers bottom-to-top to `POST /repos/{owner}/{repo}/stacks` and read back membership via `GET /repos/{owner}/{repo}/stacks?pull_request=<number>` or `GET /repos/{owner}/{repo}/stacks/<stack-number>` to assert exact order and head SHAs. Avoid `gh stack link` (it may push branches or retarget PRs) and do not install unrequested extensions or claim native linkage from base/head checks alone; otherwise keep a branch-based dependent PR chain.
5. Re-fetch all PRs and verify all edges, base/head SHAs, planned scope, and Issue coverage before returning `STATUS: complete`.

## Partial failures

On partial failure, preserve all verified PRs, branches, and commits, and return `stopped` with URLs, the unfinished stage, and safe recovery state. On retry, verify prior PRs, ownership, SHAs, and edges before resuming. Never create duplicate PRs, adopt unrelated branches, silently retarget, delete partially published state, overwrite unexpected refs, merge, close Issues, dismiss reviews, or bypass branch protection.
