# Review Lenses

Choose scopes from changed behavior and concrete risk, not filenames or generic checklists. For unscoped reviews, cover correctness/regression risk; include tests and documentation when relevant. Explicit user scope overrides the baseline.

Consider a conditional lens only when the diff implicates it:

- **Security:** authn/authz, secrets, untrusted input, serialization, file/process/network access, CI or deployment credentials.
- **Reliability/I/O:** errors, retries, fallback, cleanup, partial operations, external services, asynchronous failures.
- **Data/migrations:** schemas, formats, backfills, indexes, transactions, rollout/rollback, reader/writer compatibility. Before treating a format as legacy, verify it actually shipped (reached the default branch or a release); state created only by this PR's unmerged commits is not legacy and must not be demanded to survive crash-consistent migration between unmerged commits (see [finding validation](finding-validation.md)'s materiality floor).
- **Concurrency/lifecycle:** shared state, queues, caches, locking, timers/listeners, cancellation, idempotency, leaks, ordering.
- **API/compatibility:** public interfaces, CLI/config/environment, files/protocols, workflow inputs/outputs, consumed schemas.
- **Performance:** unbounded work, database/network calls, batching, allocation, caching, pagination, startup, long-lived resources.
- **Infrastructure/supply chain:** Actions, containers, IaC/IAM, dependencies, build/release, provenance, deployment order.
- **Observability:** critical background work, retries, recovery, transitions, distinguishable failure/partial states.
- **Documentation:** materially incorrect or incomplete changed comments, examples, defaults, commands, permissions, operational guidance, or PR title/description (mismatched scope or behavior claims, stale diagrams or verification notes, broken Issue links, or missing repository-required template sections or declarations).
- **Maintainability:** introduced duplication, speculative abstractions, needless branching or complexity without current requirements, or newly added workaround comments masking unfixed root causes and redundant narrating comments that add noise.
- **Beyond-diff:** effects that land outside the changed lines; see the gated procedure below.

## Beyond-diff lens

Trigger this lens only when the diff changes a shared or exported surface: a public function, type, or module boundary; a CLI flag, configuration key, default, or environment variable; a file, schema, or protocol format; a workflow input, output, or reusable workflow; or the lower layer of a stacked PR. Skip it for changes confined to private implementation details, so it does not add cost to every review.

When triggered:

1. Enumerate the affected surface's dependents outside the diff on the frozen head: callers and importers, configuration and environment consumers, workflows and scripts, and downstream PRs stacked on this branch. List each as affected, safe, or unverified.
2. For each dependent claimed safe, record one piece of evidence from a command run on the frozen head, such as the caller's tests, a build or type-check, or an exhaustive reference search, with the command and its trimmed output. Follow [finding-validation.md](finding-validation.md)'s reproduction rules for any command that runs PR code. Reading alone does not make a dependent safe; without such evidence, mark it unverified.
3. Treat downstream stacked PRs as names to report, not as evidence: their heads are separate snapshots, so do not mix their code into this review's evidence or mutate them.
4. Publish a finding only for a concrete break that passes the normal evidence gates. Report unverified dependents as review limitations, not findings.

This lens is read-only: execution stays in the frozen head's local working tree and never mutates GitHub state.

Use a small number of coherent scopes; split only for distinct risks. Apply [finding-validation.md](finding-validation.md)'s evidence/publication gates to security, tests, performance, compatibility, documentation, and maintainability instead of widening review into best-practice advice.
