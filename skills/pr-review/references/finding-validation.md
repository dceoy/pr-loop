# Finding Validation

Discovery yields hypotheses; try to disprove each before publishing. For each deduplicated candidate, reconstruct changed behavior on the frozen commits, inspect only code necessary to establish reachability/constraints, and look for counterevidence: upstream guards/authn, framework guarantees, tests, prior behavior, retries/cleanup, caller contracts, or unreachable paths. When a candidate questions an existing design choice, threshold, or invariant whose rationale is not obvious from the diff, inspect primary history (`git log`, `git blame`, prior commits/PRs) before concluding it is a defect.

Never publish solely because a pattern looks suspicious, violates generic best practice, or has high tool/model confidence.

## Disposition

- `confirmed`: evidence establishes a changed root cause, reachable under the target's documented preconditions in a realistic current-version workflow, with credible material impact. A candidate reachable only through the contrived chains described under the materiality floor below is not confirmed as a blocking finding, whatever its evidence level.
- `rejected`: a control, counterexample, mistaken assumption, duplicate, pre-existing unrelated behavior, unreachable path, or unsupported impact defeats the claim.
- `needs-human`: one named external fact remains necessary to resolve material merge risk; use sparingly.

Record an evidence level with every disposition: `evidence: cited | traced | executed`.

## Evidence levels

- `cited`: the claim rests on quoted diff lines, code, documentation, or contracts at the frozen commits.
- `traced`: a concrete path is followed statically from a reachable entry point through the changed code to the failure, naming the inputs or state at each step.
- `executed`: a command run against the frozen head demonstrated the failure; the command and its relevant output are recorded.

Levels are ordered `cited` < `traced` < `executed`. Record the highest level actually reached. Never claim `executed` for a command that was not run, failed to start, or failed for a reason other than the claimed defect.

Execution is not mandatory: a finding at `cited` or above remains publishable when it satisfies the disposition and evidence gates; evidence supplements, never replaces, them.

## Reproduction by execution

For correctness/reliability findings that a focused failing test or repro command can demonstrate within seconds to minutes, attempt reproduction when a safe runtime exists:

- Execute only in a secret-less isolated runtime: a disposable checkout of the frozen head without GitHub/OAuth tokens, cloud credentials, `id-token: write`, or write access to the repository, its branches, or PR state. PR code is untrusted; tool availability alone is not isolation. Never execute PR code in the runtime that holds publication credentials.
- When no such runtime is available, do not execute; keep the finding at `cited` or `traced`.
- Preserve the review-only contract: scratch tests and repro scripts stay in the disposable checkout and are never committed, pushed, or proposed as repository changes.
- Use the repository's declared test tooling and dependencies; skip execution rather than install undeclared tooling or widen runtime access.
- Attach the failing test or repro command plus its trimmed output (the failing assertion or error and exit status), with secrets and environment-specific values redacted.
- If the repro does not fail as claimed, treat that as counterevidence and re-examine the finding; do not publish it unchanged at a lower level.

## Evidence gates

- **Security:** substantiate source/trust boundary/sink and account for existing protections.
- **Correctness/reliability:** show a concrete execution/input/state causing wrong results, loss, duplication, leak, or hidden failure.
- **Tests:** name a material regression the suite would miss.
- **Performance:** identify a realistic workload, scale, frequency, or lifecycle impact.
- **Compatibility/docs:** identify the affected external contract, factual documentation mismatch, or inaccurate/stale PR title, description, diagram, or required declaration.
- **Maintainability:** show newly introduced concrete duplication, unnecessary complexity, or speculative flexibility; suggest only minimal KISS/DRY/YAGNI remediation.

Merge candidates sharing one changed root cause; keep distinct reachable failures separate. Rank impact (`critical`, `high`, `medium`, `low`), not confidence; normally suppress `low`.

## Materiality floor and severity calibration

A finding may block — publish at `critical` or `high` severity — only if it is reachable under the target's documented preconditions in a current-version workflow, and in realistic operation it can corrupt results, lose accepted work, or silently misreport (the harms that justify the highest severity, P1). A candidate that needs a contrived chain instead — several simultaneous failures, precise timing or size coincidences, concurrent writers where the contract specifies a single writer, selective out-of-band deletion of state, or other out-of-spec use — does not block: report it, if its residual risk is worth stating, as a non-blocking note at `medium` or `low` severity, with the triggering assumptions stated explicitly so the merge decision can weigh them. This floor gates blocking, not reporting, and no evidence level lifts a below-floor candidate to blocking severity: executed proof that a contrived chain works still leaves it theoretical.

Before raising a migration, upgrade, or backward-compatibility finding, verify that the state format it concerns actually shipped — reached the default branch or a release. State created only by commits inside the same unmerged PR is not legacy: do not treat an unmerged intermediate commit's format as a production schema, and do not demand crash-consistent migration paths between unmerged commits of one PR.

In a re-review round, state for each new finding whether the defect was already present before any review-fix commit — at the reviewed base or introduced by the PR's pre-fix commits — or was introduced by an intervening fix commit. The composing loop classifies new findings this way (with below-floor candidates as theoretical) for its convergence circuit breaker.

## High-severity evidence

A `critical` or `high` finding is published at that severity only with `executed` evidence: a repro command, a failing test, or equivalent run output obtained under the reproduction rules above, and only when it also passes the materiality floor above.

- Without it, whether because no secret-less isolated runtime exists, the failure is not cheaply reproducible, or the run did not complete, downgrade the finding to `medium` instead of blocking it. The downgraded finding stays publishable under the normal gates and may state the higher impact it would carry if demonstrated.
- The gate applies only to `critical` and `high`; `medium` and `low` findings need no executable evidence, and no evidence level ever raises severity.
- Never satisfy the gate by executing outside the isolation rules, such as against live systems or in a runtime holding publication credentials.

A publishable finding must arise from changed behavior, survive counterevidence, have credible impact and a proportional fix, map accurately to the diff if inline, and not repeat addressed feedback. Publish only findings strong enough to interrupt the author.
