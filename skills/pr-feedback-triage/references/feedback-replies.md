# Feedback and replies

Read at procedure step 1 when assigning dispositions, and again before publishing replies or resolving threads in step 3.

Preserve identity and provenance for each source: `thread:<id>` (inline), `comment:<id>` (PR comment), `review:<id>` (review submission), or a named non-platform source. Read all pages, revalidate historical findings on the current head, separate independent defects, and combine only the same root cause.

For every item, record source IDs, disposition (`fix`, `already addressed`, `outdated`, `answer`, `clarify`, `defer`, `won't fix`), reply guidance, and whether it should be resolved or left open. `defer` and `won't fix` count as terminal only when explicitly marked terminal. Mark generated replies `<!-- pr-feedback-triage-skill -->`; on later runs, suppress only marked operational history by the **current actor**, never other actors' messages.

An active `CHANGES_REQUESTED` remains `awaiting_re_review` until dismissed or superseded by a later approval **from the same reviewer**; a `COMMENTED` review does not clear it.
