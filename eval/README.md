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
- `fixture`: ordered operations. `commit`, `branch`, and `push` run against a local scratch repository; `open_pr`, `review`, and `wait_checks` call GitHub. `commit`, `review`, and `wait_checks` record values (`record`; `wait_checks` records the kind, app, workflow file, and name of each check that had the awaited conclusion) that later operations and expectations reference as `$fixture.NAME` or `${fixture.NAME}`. A `review` op's inline `comments` take `path`, `body`, `side`, and `start_side` as text and `line` and `start_line` as positive integers (or a whole-string reference to an integer such as `$pr_number.ALIAS`).
- `dry_run_checks`: local commands run during `dry-run` at a commit given as `$fixture.NAME` of a `commit` op's recorded SHA, for example to prove that the failing CI fixture really fails.
- `input`: the PR aliases in scope and the prompt. `${pr_url.ALIAS}` expands to the created PR URL.
- `expect.status`: allowed pr-loop statuses.
- `expect.checks`: assertions with `path`, `op` (`eq`, `ne`, `in`, `not_in`, `contains`, `gte`, `lte`, `any`, `none`, `succeeded_on_targets`), `value`, and a human-readable `why`. Paths start at `result` (the reported Result, with `prs` keyed by fixture alias) or `live` (`live.pr.ALIAS`, `live.reviews.ALIAS`, `live.checks.ALIAS`, collected after the run, and the derived `live.ci`, `live.ci_scopes`, `live.targets`, `live.change_requests`). `any`/`none` match list items against a field map; a field value of `{"ne": X}` excludes X. `succeeded_on_targets` compares `live.targets.ALIAS` (the evidence of the head and of a validated test-merge) with a list of check identities and requires every one of them to have run on the head, and every run of it on any target to have explicitly succeeded; a validated test-merge without a run of a check defers to the head, as GitHub does. A whole-string `$path` (such as `$pr_number.ALIAS`) must expand to text where a field is a string; use `${...}` to interpolate an integer or other value, which `validate` enforces before anything is created.

### Result contract

pr-loop reports its Result in prose. The harness appends instructions (`REPORT_INSTRUCTIONS` in `harness/result.py`) asking the agent to restate the same fields once more in a fenced block with info string `json pr-loop-result`. The harness validates that block against the `skills/pr-loop` Result contract (statuses, `mode`, `outstanding`, per-PR `entry_phase`, `review_isolation`, SHAs, CI vocabulary, `selected_checks` outcomes and evidence URLs, the single-PR top-level fields) and against the target: the entries must be exactly the fixture's `OWNER/REPO#NUMBER` PRs, once each, in graph order. It then cross-checks the claims against live GitHub state so a run cannot pass on self-report alone. Every scenario that expects `success` additionally requires each target PR to be open and unmerged, to carry a `COMMENTED` pr-review review by the author bound to the live base/head, and to be reported as reviewed and triaged (`triage_final_head`) at exactly the live head and reviewed at the live base. A reported `ci_remediation` must agree with its `selected_checks` outcomes, and a reported `success` cannot carry `incomplete` remediation or a remaining `feedback_blockers` entry (`abandoned` and `mixed` are terminal and allowed), nor leave a target PR with a `CHANGES_REQUESTED` review that is still in force live (`live.change_requests`), whatever blockers were reported. In every scenario and status, a PR reported with `ci_status` `passed` must have the live effective status `passed` (`live.ci`); a PR without any check or status is `unknown` and may be reported only as such. Each `verified_passed` check (`scope` is `head` or `merge`) must match a live run in that scope: its evidence URL must be that run's URL, and every live run of that check, in every scope, must have explicitly succeeded.

CI evidence (`LiveGitHub.snapshot`) is every check run and external commit status on the head and, only when validated, on the test-merge commit (ordered parents exactly base and head, the PR's merge ref, and a PR that is re-fetched after all evidence was read with the same head/base/merge SHA and head/base branch; a PR that moved is read again, and one that never settles is an error instead of being scored on a stale head; otherwise the merge coverage is `unvalidated` and counts as `unknown`). The PR's state (`open`/`closed`, merged) and branches are taken from that final read. The latest entry is kept per target SHA, scope, kind, app, name, and check suite, so a same-named check on another target or workflow never hides a failure. A GitHub Actions check run also carries the path of its workflow file (looked up from its check suite), because the check suite differs on every SHA and two workflows can each have a job of the same name. Classification follows `pr-feedback-triage/references/ci-evidence.md`: `failure`, `timed_out`, `action_required`, `startup_failure`, and `error` are `failed`; unfinished is `pending`; `success`, `skipped`, `neutral` are `passed`; `cancelled`, `stale`, and anything else is `unknown`. `live.ci.<alias>` is the effective status (the validated test-merge decides when it has results, else the head) and is compared with the reported `ci_status`; `live.ci_scopes.<alias>.head` / `.merge` judge each scope separately, and `failed-ci` requires the head scope to have passed and every check that failed when the fixture was built (same kind, app, workflow file, and name) to have explicitly succeeded again on the live head, with every run of it on a validated test-merge successful too (`live.targets.<alias>`), so a missing check, or a same-named job of another workflow, is not a pass. GitHub judges a check on the test-merge commit when that commit has a result for it and on the head otherwise ([conflicts between head commit and test merge commit](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks#conflicts-between-head-commit-and-test-merge-commit)); the fixture's `pull_request` workflow reports on the head only, so a test-merge without the check defers to the head instead of failing.

`changes-requested` judges the reviewer's reviews in submission order (`live.change_requests.<alias>`): a later `COMMENTED` keeps the request in force; a later `APPROVED` by the same reviewer, or a dismissal, clears it.

**Review provenance.** The evaluated path is the one where `pr-review` is published by the agent's own authenticated (author) account. The prompt, the fixture README, and the success check all assume that no workflow or bot publishes `pr-review` reviews in the target repository, so reusing a workflow-published review (which `skills/pr-loop` allows after verifying its successful workflow run) is out of scope and would be reported as a failure. An operator repository that has such a workflow must not be used as `--repo`.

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

The agent command receives the prompt on standard input, runs in a fresh clone of the target repository, and must have the four skills installed. Its environment has `GH_TOKEN` set to the author token; every inherited variable that carries an identity's token (under any name given to `--author-token-env`, `--reviewer-token-env`, or `--admin-token-env`), all `E2E_*` variables, and the standard GitHub token variables are removed, so the agent never receives the reviewer or administration credentials. The tokens that the selected scenarios need are chosen separately from the credentials that are withheld: every variable named by the three `--*-token-env` options is withheld (and redacted) whether or not a scenario uses that identity. The prompt and a redacted `report.json` per scenario go to `--out` (default `e2e-results/`, git-ignored); the stored Result is rebuilt from the contract's fields only (the top-level `pr`, `reviewed_head`, and `triage_final_head` only for a single-PR run) and redacted in keys as well as values; the agent's raw stdout/stderr are **not** stored unless `--save-transcripts` is given, and then only with known secret values redacted (Actions log masking does not apply to artifact files). A scenario passes only when the agent exited with status 0, every expectation held, and the target was cleaned up; the exit status is non-zero otherwise.

Target modes:

- `--owner OWNER` (disposable): each scenario gets a new private repository `pr-loop-e2e-SCENARIO-RUNID` that is deleted when the scenario ends, including on failure. Pass `--keep` to keep it for debugging.
- `--repo OWNER/NAME` (operator-provided): an existing test repository. Every branch the run creates is under `e2e/RUNID/SCENARIO/`, including the fixture's base branch, so the default branch is never touched. Afterwards the harness closes the fixture PRs and deletes the branches under that prefix. `--repo` must be exactly `OWNER/NAME` (URLs are rejected), and that value is what is both checked and used. The harness refuses to target the repository that hosts it: before anything is pushed it compares the target by name (case-insensitive) with `GITHUB_REPOSITORY`, `--host-repo`, and every GitHub remote of the harness checkout, and then resolves the target and each of those host names through the API and refuses when they have the same repository ID (a renamed repository keeps answering to its old name). The target must be readable and initialized (its default branch must exist; an empty repository would make the first fixture branch the default branch and could not be cleaned up), and the run then uses its canonical `full_name`. A host whose repository ID cannot be determined stops the run before anything is written, because an unreadable host is not evidence that it is a different repository (under Actions the `GITHUB_REPOSITORY_ID` of the run supplies the host's ID without a read). If nothing identifies the host, the run is refused too; declare it with `--host-repo OWNER/NAME`.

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

For a fine-grained token on a private repository, also grant Commit statuses: read — it is separate from Checks, and the harness reads `/commits/{sha}/statuses` for every scenario's CI evidence — and Actions: read, which the harness needs to look up the workflow file of each GitHub Actions check run (`/actions/runs?check_suite_id=...`).

## Constraints

- The workflow's `GITHUB_TOKEN` is scoped to this repository and cannot create or delete repositories, so disposable mode depends on operator-provisioned tokens. Without them, use `--repo` with an operator-provided test repository.
- Use a dedicated test user or organization that owns nothing else: the agent runs unattended with the author token, and repository deletion needs administration rights. Keep administration in `E2E_ADMIN_TOKEN` so the agent's token does not carry it.
- `failed-ci` needs GitHub Actions enabled for new repositories under the test owner (or in the operator repository).
- Results depend on model behaviour and GitHub timing. Treat a single failure as a signal to inspect the report (and the transcript when `--save-transcripts` was given), not as proof of a regression.
