# GitHub Posting

Publish review feedback once, after final arbitration.

## Signature

End every published top-level body (review body, triage reply, or PR description) — not inline review comments — with one signature line before any hidden markers:

```text
<sub>👾 Posted by <agent> · <model> · <skill></sub>
```

- Populate `<agent>` (e.g., Claude Code, Codex, pi) and `<model>` (resolved model ID, optional display-name prefix) solely from runtime identity. Append `(alias)` if only an alias is known, or use `unknown` if unavailable; do not guess or expand aliases.
- Treat this line as informational only; rely on hidden markers and verified provenance for deduplication, ownership, or review reuse.
- In PR bodies, replace any auto-attribution line (such as `🤖 Generated with ...`) instead of stacking both.
- Exception: when session, user, or repository instructions require their own attribution line, use that line instead of this signature; when they forbid model identifiers, omit `<model>` and its separator.

## Posting contract

Unless `dry-run` or `no-post` was requested, the review is incomplete until GitHub persists one `COMMENT` review tied to the frozen head with a non-empty top-level body (even when clean) and fresh run markers:

```text
<!-- pr-review-skill -->
<!-- pr-review-skill-run: <reviewed-head-sha>-<fresh-UTC-timestamp-and-random-nonce> -->
<!-- pr-review-skill-base: <reviewed-base-sha> -->
```

Generate a fresh run marker per invocation and record the frozen base commit SHA (not branch name) so `pr-loop` can verify exact-pair reuse alongside authenticated author or workflow provenance.

## Snapshot rule

- **Caller-frozen target:** bind publication explicitly to the frozen commit even if the live head moved (rendering comments outdated is fine). Do not fall back to an unbound current-head review; stop with `unsupported` before discovery if commit-bound posting is unavailable.
- **Standalone without caller target:** prefer commit-bound posting; if unavailable, re-fetch the live head immediately before mutation and publish only if it still equals the frozen SHA (otherwise discard and restart on the new live head).
- **Duplicate suppression:** immediately before mutation (before the standalone live-head check), re-fetch existing feedback solely to drop findings whose root cause is already covered on the reviewed snapshot; do not alter frozen analysis using newer-head code.

## Inline vs top-level and finding prose

Place specific actionable findings inline only when they anchor unambiguously to a changed line on the reviewed snapshot; put cross-file, unanchorable, `needs-human`, and clean-result items in the top-level review body without duplicating across both.

Write for an intelligent, low-context reader in plain, direct technical prose (active voice, consistent terms; no generic best practices, tutorials, or suggestions without a concrete failure):

- State the wrong changed behavior, failing condition/impact, and smallest useful fix.
- Include `Evidence: cited`, `Evidence: traced`, or `Evidence: executed` (with repro command and trimmed output for `executed`), plus the post-gate severity from [finding validation](finding-validation.md) and any downgrade reason (lack of executable evidence or below-floor assumptions).
- Explicitly adjudicate any published triage dispute (sustain by withdrawing/downgrading, or overrule with rebutting evidence).

When no publishable findings remain, submit a non-empty `COMMENT` review such as `No new actionable findings were found in this review pass.` without implying approval or resolving unrelated feedback.

## Verification

Re-fetch reviews and inline comments after submission; exit status, HTTP success, or a returned review ID alone is insufficient. Verify the current-run `COMMENT` review persisted with the frozen head (when exposed), intended body, fresh run and base markers, and every inline comment at its expected location. On inconclusive verification, re-read once for propagation delay rather than creating a duplicate review; if still unverified, report publication failure. In `dry-run`/`no-post`, skip mutation and return findings stating nothing was posted.
