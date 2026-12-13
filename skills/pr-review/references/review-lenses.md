# Review Lenses

Select a small set of risk-driven scopes from changed behavior, not filenames or generic checklists. Unscoped reviews cover correctness/regression risk plus relevant tests and docs; explicit user scope overrides this baseline. Apply [finding validation](finding-validation.md)'s gates to every lens rather than offering generic best-practice advice.

Activate a conditional lens only when the diff implicates it:

- **Security:** authn/authz, secrets, untrusted input, serialization, file/process/network access, CI/deployment credentials.
- **Reliability/I/O:** error handling, retries, fallbacks, cleanup, partial operations, external services, async failures.
- **Data/migrations:** schemas, formats, backfills, indexes, transactions, rollout/rollback, reader/writer compatibility (verify formats actually shipped before treating them as legacy; see [finding validation](finding-validation.md)).
- **Concurrency/lifecycle:** shared state, queues, caches, locking, timers/listeners, cancellation, idempotency, leaks, ordering.
- **API/compatibility:** public interfaces, CLI/config/env, files/protocols, workflow inputs/outputs, consumed schemas.
- **Performance:** unbounded work, DB/network calls, batching, allocation, caching, pagination, startup, long-lived resources.
- **Infrastructure/supply chain:** Actions, containers, IaC/IAM, dependencies, build/release, provenance, deployment order.
- **Observability:** background work, retries, recovery, state transitions, distinguishable failure/partial states.
- **Documentation:** materially wrong or incomplete comments, examples, defaults, commands, permissions, or PR title/description (mismatched behavior claims, stale diagrams/verification notes, broken Issue links, missing required sections/declarations).
- **Maintainability:** newly introduced duplication, speculative abstractions, needless complexity, workaround comments masking fixable defects, or redundant narrating comments.
- **Beyond-diff:** effects outside changed lines (gated below).

## Beyond-diff lens

Trigger only when the diff changes a shared/exported surface (public function/type/module boundary, CLI flag, config/env key or default, file/schema/protocol format, workflow interface, or lower layer of a stacked PR). Skip for private implementation changes.

1. Enumerate outside-diff dependents on the frozen head (callers/importers, config/env consumers, workflows/scripts, downstream stacked PRs) as affected, safe, or unverified.
2. Claim a dependent `safe` only with command evidence run on the frozen head (caller tests, build/type-check, or exhaustive reference search, following [finding validation](finding-validation.md)'s execution rules); reading alone leaves it `unverified`.
3. If the PR deletes, moves, or renames a referenced symbol, also search the frozen base for references added since the merge base and check whether the merged tree breaks; record that base-side evidence apart from head evidence.
4. Treat downstream stacked PRs as names to report, never mixing their code into this snapshot or mutating them.
5. Publish findings only for concrete breaks passing the normal gates; report unverified dependents as review limitations. Read-only in the frozen-head tree.
