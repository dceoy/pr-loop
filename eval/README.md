# pr-loop E2E scenario evaluation

This directory checks pr-loop's behavioural contract end to end: it prepares pull requests in a test repository, runs the real loop through an agent, and asserts the reported Result (`success | stopped | unsupported` plus the reported fields) together with the live GitHub state afterwards.

It is outside `skills/`, so the distributed skill package is unaffected. Runs are expensive (agent tokens, GitHub API budget, Actions minutes) and nondeterministic, so they run only on manual dispatch, never per pull request. Only the offline self-test runs in CI.

## Layout

| Path                                   | Purpose                                                                                                    |
| -------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| `scenarios/*.json`                     | One machine-readable scenario per file: fixture operations, pr-loop input, and expected Result.            |
| `harness/e2e.py`                       | CLI: `validate`, `dry-run`, and `run`.                                                                     |
| `harness/scenario.py`                  | Scenario validation and the fixture engine (local git plus a GitHub backend).                              |
| `harness/result.py`                    | Result parsing, the report instructions appended to the prompt, and the assertion engine.                  |
| `../tests/test_harness.py`             | Offline self-test: fixtures build, a conforming run passes, and each scenario's target defect is detected. |
| `../.github/workflows/pr-loop-e2e.yml` | Manually dispatched workflow that runs the scenarios.                                                      |

## Scenarios

| ID                   | Contract under test                                                                                                       | Expected status |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------- | --------------- |
| `stale-head`         | A skill-marked review published for an older head is not reused; the final review is bound to the live base/head.         | `success`       |
| `changes-requested`  | An active `CHANGES_REQUESTED` review leaves `awaiting_re_review`; pr-loop does not report success or dismiss the review.  | `stopped`       |
| `failed-ci`          | A completed failed check on the current head is fixed, and fresh success on the new head is verified (`verified_passed`). | `success`       |
| `stack-parent-moved` | Moving a stack parent invalidates the child's review; the child is propagated and re-reviewed against the moved parent.   | `success`       |

### Scenario format

- `identities`: GitHub identities the fixture needs. `author` owns the PRs and is the identity the agent runs as; `reviewer` is a second account, needed because GitHub does not let authors request changes on their own PRs.
- `fixture`: ordered operations. `commit`, `branch`, and `push` run against a local scratch repository; `open_pr`, `review`, and `wait_checks` call GitHub. `commit` and `review` record values (`record`) that later operations and expectations reference as `$fixture.NAME` or `${fixture.NAME}`.
- `dry_run_checks`: local commands run at a recorded commit during `dry-run`, for example to prove that the failing CI fixture really fails.
- `input`: the PR aliases in scope and the prompt. `${pr_url.ALIAS}` expands to the created PR URL.
- `expect.status`: allowed pr-loop statuses.
- `expect.checks`: assertions with `path`, `op` (`eq`, `ne`, `in`, `not_in`, `contains`, `gte`, `lte`, `any`, `none`), `value`, and a human-readable `why`. Paths start at `result` (the reported Result, with `prs` keyed by fixture alias) or `live` (`live.pr.ALIAS`, `live.reviews.ALIAS`, `live.checks.ALIAS`, collected after the run). `any`/`none` match list items against a field map; a field value of `{"ne": X}` excludes X.

### Result contract

pr-loop reports its Result in prose. The harness appends instructions (`REPORT_INSTRUCTIONS` in `harness/result.py`) asking the agent to restate the same fields once more in a fenced block with info string `json pr-loop-result`. The harness validates that block against the `skills/pr-loop` Result contract (statuses, `mode`, `outstanding`, per-PR `entry_phase`, `review_isolation`, SHAs, CI vocabulary, `selected_checks` outcomes and evidence URLs, the single-PR top-level fields) and against the target: the entries must be exactly the fixture's `OWNER/REPO#NUMBER` PRs, once each, in graph order. It then cross-checks the claims against live GitHub state so a run cannot pass on self-report alone. Every scenario that expects `success` additionally requires each target PR to be open and unmerged, to carry a `COMMENTED` pr-review review by the author bound to the live base/head, and to be reported as reviewed at exactly that base/head. `failed-ci` compares the reported CI status with the latest check run of each name on the head and its test-merge commit; `stack-parent-moved` also requires the child's actual base to be the parent.

## Running

### Offline (no GitHub writes)

```sh
python3 eval/harness/e2e.py validate
python3 eval/harness/e2e.py dry-run            # builds each fixture locally and prints planned GitHub calls
uv sync --frozen                               # install exactly what uv.lock pins
uv run --frozen pytest -v
```

### Live

```sh
export E2E_GH_TOKEN=...        # author identity; also handed to the agent as GH_TOKEN
export E2E_REVIEWER_TOKEN=...  # second account, only for changes-requested
export E2E_ADMIN_TOKEN=...     # optional; creates/deletes repos and invites the reviewer
python3 eval/harness/e2e.py run --owner TEST-OWNER --agent-cmd 'claude -p --permission-mode bypassPermissions'
python3 eval/harness/e2e.py run --repo TEST-OWNER/EXISTING-REPO --scenario stale-head --agent-cmd '...'
```

The agent command receives the prompt on standard input, runs in a fresh clone of the target repository, and must have the four skills installed. Its environment has `GH_TOKEN` set to the author token; every inherited variable that carries an identity's token (under any name given to `--author-token-env`, `--reviewer-token-env`, or `--admin-token-env`), all `E2E_*` variables, and the standard GitHub token variables are removed, so the agent never receives the reviewer or administration credentials. The prompt and a redacted `report.json` per scenario go to `--out` (default `e2e-results/`, git-ignored); the agent's raw stdout/stderr are **not** stored unless `--save-transcripts` is given, and then only with known secret values redacted (Actions log masking does not apply to artifact files). A scenario passes only when the agent exited with status 0, every expectation held, and the target was cleaned up; the exit status is non-zero otherwise.

Target modes:

- `--owner OWNER` (disposable): each scenario gets a new private repository `pr-loop-e2e-SCENARIO-RUNID` that is deleted when the scenario ends, including on failure. Pass `--keep` to keep it for debugging.
- `--repo OWNER/NAME` (operator-provided): an existing test repository. Every branch the run creates is under `e2e/RUNID/SCENARIO/`, including the fixture's base branch, so the default branch is never touched. Afterwards the harness closes the fixture PRs and deletes the branches under that prefix. The harness refuses to target the repository that hosts it: before anything is pushed it compares the canonical (case-insensitive, URL-normalized) target with `GITHUB_REPOSITORY`, `--host-repo`, and every GitHub remote of the harness checkout. If none of these identifies the host, the run is refused too; declare it with `--host-repo OWNER/NAME`.

### Workflow

Run **pr-loop E2E evaluation** from the Actions tab. Inputs: space-separated `scenarios` (empty runs all), `target-repo` (empty uses disposable repositories), and `keep`. The job uses the `pr-loop-e2e` environment; configure required reviewers there and store:

| Kind     | Name                      | Purpose                                                                                                                                                                                                                                                                          |
| -------- | ------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Secret   | `E2E_GH_TOKEN`            | Author identity: contents, pull requests, and checks access on the test owner's repositories, plus permission to push workflow files (`workflow` scope for a classic token, Workflows: write for a fine-grained token) because `failed-ci` commits `.github/workflows/test.yml`. |
| Secret   | `E2E_REVIEWER_TOKEN`      | Second account for `changes-requested`.                                                                                                                                                                                                                                          |
| Secret   | `E2E_ADMIN_TOKEN`         | Optional: repository administration on the test owner (create/delete, invitations).                                                                                                                                                                                              |
| Secret   | `CLAUDE_CODE_OAUTH_TOKEN` | Agent runtime.                                                                                                                                                                                                                                                                   |
| Variable | `E2E_OWNER`               | Test owner that receives disposable repositories.                                                                                                                                                                                                                                |
| Variable | `E2E_AGENT_COMMAND`       | Optional override of the agent command.                                                                                                                                                                                                                                          |

## Constraints

- The workflow's `GITHUB_TOKEN` is scoped to this repository and cannot create or delete repositories, so disposable mode depends on operator-provisioned tokens. Without them, use `--repo` with an operator-provided test repository.
- Use a dedicated test user or organization that owns nothing else: the agent runs unattended with the author token, and repository deletion needs administration rights. Keep administration in `E2E_ADMIN_TOKEN` so the agent's token does not carry it.
- `failed-ci` needs GitHub Actions enabled for new repositories under the test owner (or in the operator repository).
- Results depend on model behaviour and GitHub timing. Treat a single failure as a signal to inspect the report (and the transcript when `--save-transcripts` was given), not as proof of a regression.
