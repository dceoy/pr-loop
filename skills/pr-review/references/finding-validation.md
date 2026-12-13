# Finding Validation

Discovery yields hypotheses; try to disprove each before publishing. Reconstruct changed behavior on the frozen commits, inspect only the code needed to verify reachability and constraints, and check counterevidence (upstream guards/authn, framework guarantees, tests, prior behavior, retries/cleanup, caller contracts, unreachable paths). When questioning an existing design choice, threshold, or invariant, inspect `git log`, `git blame`, or prior PRs before calling it a defect. Do not publish solely for suspicious patterns, generic best-practice violations, or model confidence.

## Disposition and evidence levels

- `confirmed`: changed root cause (including a pre-existing defect the PR copies into new code or newly makes reachable), reachable under documented preconditions in a realistic current-version workflow, with credible material impact.
- `rejected`: defeated by a control, counterexample, mistaken assumption, duplicate, pre-existing behavior the PR neither copies nor newly reaches, unreachable path, or unsupported impact.
- `needs-human`: one named external fact is required to resolve material merge risk; use sparingly.

Record the highest reached evidence level with every disposition: `evidence: cited | traced | executed` (`cited` < `traced` < `executed`).

- `cited`: grounded in quoted diff lines, code, docs, or contracts at the frozen commits.
- `traced`: concrete static path from a reachable entry point through changed code to the failure, naming inputs/state at each step.
- `executed`: a command run against the frozen head demonstrated the failure, with command and trimmed output recorded. Never claim `executed` if the command did not run, failed to start, or failed for a different reason.

Execution is optional: `cited` and `traced` findings remain publishable when they pass the gates below.

## Reproduction by execution

For correctness or reliability findings cheaply reproducible by a focused failing test or command, attempt reproduction only when a secret-less isolated runtime exists (a disposable frozen-head checkout with no GitHub/OAuth tokens, cloud credentials, `id-token: write`, or repo/PR write access; never execute untrusted PR code in a runtime holding publication credentials):

- Without that isolation, stay at `cited` or `traced`.
- Use only repo-declared tooling/dependencies; keep scratch repro scripts in the disposable checkout and never commit, push, or propose them.
- Attach the command and trimmed failure output (error/assertion and exit status) with secrets and environment values redacted.
- If the repro does not fail as claimed, treat it as counterevidence and re-examine rather than publishing unchanged at a lower level.

## Evidence gates

- **Security:** substantiate source, trust boundary, and sink while accounting for existing protections.
- **Correctness/reliability:** show concrete input/state causing wrong results, loss, duplication, leak, or hidden failure.
- **Tests:** name a material regression the suite would miss.
- **Performance:** show realistic workload, scale, frequency, or lifecycle impact.
- **Compatibility/docs:** name the affected external contract, factual doc mismatch, or stale/inaccurate PR title, description, diagram, or required declaration.
- **Maintainability:** show newly introduced duplication, unnecessary complexity, or speculative flexibility, with minimal KISS/DRY/YAGNI remediation.

Merge candidates sharing one root cause; keep distinct reachable failures separate. Rank by impact (`critical`, `high`, `medium`, `low`), normally suppressing `low`.

## Materiality floor and high-severity gate

A finding may publish at blocking severity (`critical` or `high`) only if it satisfies **both**:

1. **Materiality floor:** reachable under documented preconditions in a current-version workflow, causing realistic-operation harm (corrupted results, lost accepted work, or silent misreporting). Candidates requiring contrived chains (simultaneous failures, precise timing/size coincidences, concurrent writers violating a single-writer contract, selective out-of-band state deletion, or out-of-spec use) never block even with `executed` proof; if worth noting, publish as non-blocking `medium` or `low` with triggering assumptions stated.
2. **Executable evidence:** `executed` proof obtained under the isolation rules above. Without it (no isolated runtime, not cheaply reproducible, or incomplete run), downgrade `critical`/`high` to `medium` (noting the higher potential impact if demonstrated). `medium` and `low` need no executable evidence, and evidence never raises severity.

For migration or backward-compatibility findings, verify the format actually shipped (default branch or release); state created only by unmerged commits in this PR is not legacy.

In re-review rounds, classify each new finding as original (present before any review-fix commit) or fix-introduced (created by an intervening fix commit) so `pr-loop` can evaluate its convergence circuit breaker. Publish only findings strong enough to interrupt the author.
