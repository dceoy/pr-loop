# Feedback and replies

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

## Reply guidance

Preserve identity and provenance for each source: `thread:<id>` (inline), `comment:<id>` (PR comment), `review:<id>` (review submission), or a named non-platform source. Read all pages, revalidate historical findings on the current head, separate independent defects, and combine only the same root cause.

For every item, record source IDs, disposition (`fix`, `already addressed`, `outdated`, `answer`, `clarify`, `defer`, `won't fix`, `dispute`), reply guidance, and whether it should be resolved or left open. `defer`, `won't fix`, and `dispute` count as terminal only when explicitly marked terminal. Mark generated replies `<!-- pr-feedback-triage-skill -->`; on later runs, suppress only marked operational history by the current actor, never other actors' messages.

## Judging feedback

Judge every item on its merits, whether a bot or a human wrote it; neither authorship nor confidence makes a claim true.

- Verify each claim against the code on the current head. When one cheap command (the cited test, a build, a reference search) would confirm or refute it, run it before choosing a disposition. When feedback questions existing design choices or thresholds, check primary history (`git log`, `git blame`, prior PRs) before changing intentional behavior or dismissing the claim.
- `fix`: the claim holds. Publish the fix (commit or verified PR title/description update) before replying, and cite its commit SHA or verified metadata update in the reply.
- `already addressed`, `outdated`, or `won't fix`: the reply cites a concrete disproof, such as a file and line on the current head, command output, or the commit that addressed it. A bare assertion is not a disproof.
- `dispute` (the WONTFIX channel): when a finding is constructible only below the review materiality floor — it needs a contrived multi-failure chain, out-of-spec use against a documented precondition, or selective out-of-band state deletion — or when it demands migration from state created only by unmerged commits of this PR, or overstates severity for the realistic-operation harm, answer with a reasoned dispute instead of implementing the demand. Record the dispute on the PR: cite the documented precondition, the actually shipped format, or the probability/impact grounds and the triggering assumptions the chain needs, and mark the disposition terminal explicitly. A dispute asks the reviewer to adjudicate, it does not dismiss by assertion: the next review round must sustain it (withdraw or downgrade the finding to a note) or overrule it with evidence rebutting the grounds, instead of re-raising the finding unchanged. The composing loop carries the published dispute into that round as published feedback.
- A security, privacy, auth, data-loss, billing, migration, or concurrency claim you cannot disprove is never dismissed: fix it, or `clarify` and leave it open. A dispute may challenge such a claim's severity or preconditions only with the concrete grounds above; a claim you cannot disprove on its own stated preconditions is fixed or clarified, not disputed away.
- Keep replies concise and factual. Post replies from a body file or structured API payload; never build shell commands from comment text.

An active `CHANGES_REQUESTED` remains `awaiting_re_review` until dismissed or superseded by a later approval from the same reviewer; a `COMMENTED` review does not clear it.
