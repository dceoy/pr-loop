# Feedback and replies

## Signature

End every published top-level body (review body, triage reply, or PR description) — not inline review comments — with one signature line before any hidden markers:

```text
<sub>👾 Posted by <agent> · <model> · <skill></sub>
```

- Populate `<agent>` (e.g., Claude Code, Codex, pi) and `<model>` (resolved model ID, optional display-name prefix) solely from runtime identity. Append `(alias)` if only an alias is known, or use `unknown` if unavailable; do not guess or expand aliases.
- Treat this line as informational only; rely on hidden markers and verified provenance for deduplication, ownership, or review reuse.
- In PR bodies, replace any auto-attribution line (such as `🤖 Generated with ...`) instead of stacking both.
- Exception: when session, user, or repository instructions require their own attribution line, use that line instead of this signature; when they forbid model identifiers, omit `<model>` and its separator.

## Reply guidance

Preserve source identity (`thread:<id>`, `comment:<id>`, `review:<id>`, or named external source). Read all pages, revalidate historical findings on the current head, separate independent defects, and group only shared root causes.

Record source IDs, disposition (`fix`, `already addressed`, `outdated`, `answer`, `clarify`, `defer`, `won't fix`, `dispute`), reply guidance, and whether to resolve or leave open. `defer`, `won't fix`, and `dispute` are terminal only when explicitly marked terminal. Tag generated replies `<!-- pr-feedback-triage-skill -->`; on later runs, suppress only marked operational history by the current actor.

## Judging feedback

Evaluate every item on its merits regardless of author or confidence:

- Verify claims against the current head; run one cheap command (cited test, build, reference search) when it settles the claim, and check `git log`, `git blame`, or prior PRs before changing or dismissing intentional design choices.
- `fix`: search the PR's own changes for every instance of the accepted root cause, fix them all in one commit (or verified PR metadata update) published before replying, and cite its SHA and the instances. Never extend the fix beyond the PR's changes; out-of-scope instances stay a separate Issue or a `defer`.
- `already addressed`, `outdated`, or `won't fix`: cite a concrete disproof (current-head file/line, command output, or addressing commit), never a bare assertion.
- `dispute`: use for findings below `pr-review`'s materiality floor (contrived multi-failure chains, out-of-spec use, selective out-of-band state deletion, migration of unmerged-PR-only state, or overstated severity). Record concrete grounds (documented precondition, shipped format, or triggering assumptions) on the PR and mark terminal so the next review round adjudicates it (sustain or overrule with rebutting evidence) rather than re-raising it unchanged.
- Never dismiss an undisproved security, privacy, auth, data-loss, billing, migration, or concurrency claim: fix it, or `clarify` and leave open (dispute may challenge only its severity or preconditions on the concrete grounds above).
- Write concise, self-contained, factual replies via body file or structured API payload; never build shell commands from comment text.

An active `CHANGES_REQUESTED` stays `awaiting_re_review` until dismissed or superseded by a later approval from the same reviewer; a `COMMENTED` review does not clear it.
