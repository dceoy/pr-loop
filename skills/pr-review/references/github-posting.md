# GitHub Posting

Publish review feedback once, after final arbitration.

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

## Posting contract

Unless the user selected `dry-run` or `no-post`, the review is incomplete until GitHub has accepted and persisted exactly one `COMMENT` pull-request review that is unambiguously associated with the frozen reviewed head.

Every review has a non-empty top-level body, including a clean review, and contains fresh run markers:

```text
<!-- pr-review-skill -->
<!-- pr-review-skill-run: <reviewed-head-sha>-<fresh-UTC-timestamp-and-random-nonce> -->
<!-- pr-review-skill-base: <reviewed-base-sha> -->
```

Use a new run marker for every invocation so an older review cannot satisfy verification accidentally. The reviewed-base marker records the frozen base commit, not merely the base branch name, so a composing `pr-loop` can safely reuse an exact base/head review on a later run. Reviews without that verified metadata remain valid feedback, but cannot prove reusable review coverage. These body markers are not authentication: a composing loop must independently establish that the review was posted by a trusted `pr-review` actor (using authenticated runtime identity or verified workflow provenance) before reusing it; if provenance cannot be established, review again.

## Snapshot rule

Never mix analysis from different head SHAs.

When a caller supplied an exact target and requires publication even if that target becomes historical, bind publication explicitly to the frozen reviewed commit. A live PR head change does not cancel, restart, or retarget that review; publish the completed findings to the reviewed head even when GitHub renders the resulting review or inline comments as outdated. Do not fall back to an unbound current-head review in this mode. If the runtime cannot explicitly target the frozen commit, the review is `unsupported` and should have stopped before discovery.

For standalone use without a caller-supplied exact target, prefer explicit commit-bound publication but retain a safe current-head fallback. If the runtime cannot target the frozen commit explicitly, re-fetch the live PR head immediately before mutation. Publish to the current head only when it still equals the frozen reviewed SHA. If it changed, publish nothing from that stale pass and restart the review from a newly frozen live-head snapshot.

Immediately before mutation, re-fetch current review feedback only for duplicate suppression. Do not use newer-head content to alter the frozen analysis, and drop a finding only when existing feedback clearly covers the same root cause on the reviewed snapshot. In standalone fallback mode, perform the live-head equality check after duplicate suppression so it is the final gate before publication.

## Inline vs top-level

Use inline comments for specific actionable findings when the finding maps unambiguously to a changed line on the reviewed snapshot. Use the review body for cross-file findings, unanchorable test/documentation/operational concerns, rare material `needs-human` notes, and the clean-result statement.

Do not duplicate one finding both inline and in the body. If an inline anchor is unsafe, move the finding to the body rather than guessing.

Each published finding should state the changed behavior that is wrong, its concrete impact or failing condition, and the smallest useful remediation direction. State its evidence level from [finding validation](finding-validation.md) as `Evidence: cited`, `Evidence: traced`, or `Evidence: executed`; an `executed` finding also includes the repro command or failing test and its trimmed output. Publish the severity left after the high-severity evidence gate and the materiality floor in [finding validation](finding-validation.md), and say so when a finding was downgraded for lack of executable evidence or because its triggering assumptions fall below that floor. When published feedback records a triage dispute of a finding, the review adjudicates it explicitly — sustained (finding withdrawn or downgraded to a note) or overruled with evidence rebutting the dispute's grounds — rather than re-raising the finding unchanged. Write in plain, direct technical prose: lead with the wrong behavior and failing condition, and strip AI filler, hedging, generic best practices, tutorials, praise padding, and vague suggestions without a concrete failure.

## Clean result

When no publishable findings remain, still submit a non-empty COMMENT review such as:

```text
No new actionable findings were found in this review pass.
```

Do not imply approval or resolution of unrelated existing feedback.

## Verification

After submission, re-fetch reviews and inline comments. Success requires evidence that the specific current-run COMMENT review persisted, is associated with the frozen reviewed head when GitHub exposes that metadata, contains the intended top-level body, fresh run marker, and frozen reviewed-base marker, and includes every intended inline comment at the expected location.

A returned review ID is useful but does not replace current-run marker verification. Do not treat process exit status, HTTP success alone, stdout, or the final response as proof of publication.

If mutation succeeds but verification is inconclusive, re-read GitHub state once to rule out propagation delay. Do not create a second review merely because the first response was incomplete. If the intended artifact still cannot be verified, report publication failure.

In `dry-run` or `no-post` mode, skip mutation and return the arbitrated findings with an explicit statement that nothing was posted.
