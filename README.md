# pr-loop

> GitHub-native, race-safe Agentic Issue- and Task-Driven Development skills.

`pr-loop` provides five portable skills that can be used independently, with `pr-loop` composing the other four into an end-to-end PR loop.

- [`issue-to-pr`](skills/issue-to-pr/SKILL.md): plan one or more same-repository Issues as single, independent, or stacked PRs, then create and verify each PR.
- [`task-to-pr`](skills/task-to-pr/SKILL.md): turn a direct task prompt or existing local changes into single, independent, or stacked PRs without requiring an Issue, then verify each PR.
- [`pr-review`](skills/pr-review/SKILL.md): review one frozen PR head with adaptive risk-driven analysis and verified `COMMENT` publication.
- [`pr-feedback-triage`](skills/pr-feedback-triage/SKILL.md): reconcile feedback, failed current-head CI, and merge conflicts, apply focused fixes, and finish replies/resolutions.
- [`pr-loop`](skills/pr-loop/SKILL.md): compose those phases across each PR in dependency order until every final base/head snapshot is reviewed, published feedback is reconciled, and completed CI failures are assessed.

Each standalone skill owns its own mechanics and result contract. The composite skill reuses those procedures without duplicating their policies.

## Flow

```mermaid
flowchart LR
  I[Issue] --> P[issue-to-pr] --> PR[One or more pull requests]
  W[Task or local changes] --> C[task-to-pr] --> PR
  PR --> Q{Published reviews, inline feedback, or conflicts?}
  Q -->|yes| T[Initial pr-feedback-triage]
  T -->|complete or only awaiting re-review| V{Exact base/head reviewed?}
  T -->|other blocker| X[Stopped]
  Q -->|no| V
  V -->|no| R[pr-review<br/>frozen head]
  V -->|yes| F[pr-feedback-triage<br/>feedback + current-head CI + conflicts]
  R --> F
  F --> D{Post-triage state?}
  D -->|head changed| R
  D -->|feedback changed| F
  D -->|stable + feedback blocker| X[Stopped]
  D -->|stable + reconciled| S[Success]
  P -->|cannot complete| X
  C -->|cannot complete| X
```

`issue-to-pr` and `task-to-pr` default to one PR. They create independent PRs for unrelated changes or stacked PRs when successive changes depend on earlier ones, including when an Issue or request explicitly requires multiple PRs. Each stack is a linear chain rooted at the target branch; independent branches remain separate. See multi-PR behavior for [`issue-to-pr`](skills/issue-to-pr/references/multi-pr.md) and [`task-to-pr`](skills/task-to-pr/references/multi-pr.md).

For an existing pull request with submitted reviews or inline review comments (including feedback on earlier heads), or one GitHub reports as conflicting with its base, `pr-loop` runs `pr-feedback-triage` first; otherwise it starts at review verification. A published `pr-review` is reused only when its authenticated author/workflow provenance and persisted review commit plus base/head markers verify the exact current pair; otherwise a new review follows triage. An initial triage stopped **only** by an active `CHANGES_REQUESTED` approval blocker can still proceed to review after all fixes and checks are verified, but cannot report success while approval remains outstanding. The entry decision is made once per PR. Only the requested PR is processed unless a requested stack can be verified. Stacked PR feedback is reconciled bottom-up; changes to a lower layer invalidate affected downstream reviews, and a descendant whose propagation conflicts or fails is routed through triage's merge-conflict resolution with a propagation-failure trigger, even if GitHub reports it as mergeable (when the parent is already incorporated and the current base/head is `MERGEABLE`, triage verifies the existing head instead of merging; a conflicting pair still enters the merge budget check).

## Core guarantees

- Signed publications: the publishing agent and model are self-declared for information, not authentication.
- Single writer: at most one repository writer is active during a mutation phase, and GitHub mutations are serialized against validated state.
- Exact implementation base: `issue-to-pr` and `task-to-pr` pin the target base and each dependent layer's verified parent, and publish fresh verified PR branches.
- Frozen-head review: `pr-review` analyzes one immutable snapshot and, when composed, publishes explicitly against that reviewed SHA.
- Live-head triage: `pr-feedback-triage` follows current head/feedback changes, diagnoses completed current-head CI failures, and rejects stale prepared actions before mutation.
- Model-directed recovery: triage autonomously diagnoses recoverable failures and chooses safe, bounded remediation without relaxing QA or publication gates.
- Merge-conflict resolution: triage merges the current base into a conflicting PR branch (never rebases or force-pushes), resolves conflicts preserving both sides' intent, runs real QA, publishes with an expected-SHA update, and verifies GitHub no longer reports a conflict, within 3 conflict-resolution attempts per PR; exhausting them while a conflict or an unincorporated propagation parent still needs a merge is reported as `abandoned`. A conflict cleared externally, by another writer's head or a base-only change, is verified without counting an attempt and requires review of the new base/head pair. Binary, modify/delete, and rename conflicts are always aborted; other conflicts needing a semantic decision or lacking evidence for the combined content are aborted too, without publishing, and reported. Mergeability that stays `UNKNOWN` beyond 15 minutes per base/head pair stops with the observed state, and `resolved` requires an affirmative `MERGEABLE`.
- Final-head/base review: if triage (including a merge-conflict resolution) or stack propagation changes a reviewed head or base, `pr-loop` requires another review of the affected snapshot before success.
- Convergent review loop: a finding blocks only above `pr-review`'s materiality floor — reachable under documented preconditions in a current-version workflow, with state created only by unmerged commits not treated as legacy — triage may dispute a finding on stated grounds for the next review round to adjudicate, and `pr-loop` stops and escalates to the owner with an approve-point assessment when a round's new findings are exclusively theoretical or fix-introduced or the round cap is reached, instead of looping indefinitely.
- Fail closed: unsafe repository state, unresolved required QA/publication failures, stale state, exhausted mandatory review/reconciliation limits, missing mandatory capabilities, unresolved actionable feedback, unresolved merge conflicts, or active `CHANGES_REQUESTED` reviews stop the relevant procedure.
- No third-party wait: triage published bot/human feedback, but never await pending or running third-party reviews or future comments.
- CI remediation: completed failed checks are diagnosed and fixed when in scope; only selected repaired checks are polled (up to 15 minutes per new head), while unrelated pending checks are not. Each fix requires fresh SHA-bound success or explicit abandonment.
- Completion is not merge readiness: final-head CI status (passed/failed/pending/unknown), branch protection, and deployment/acceptance checks are reported separately; no protections are bypassed and no merge is implied.

## Requirements

- Git and authenticated GitHub access through `gh` or an equivalent integration.
- A coding-agent runtime with GitHub/repository access and finite loop bounds. `pr-loop` defaults to 3 review rounds per PR and 3 graph passes for multi-PR runs; `pr-feedback-triage` defaults to 9 restarts and 3 conflict-resolution attempts per PR.
- For GitHub-native stacked PR linkage, repository support and a suitable stack-aware client (such as `gh stack`) are required. The skills do not install tools; when unavailable, they may produce explicitly identified ordinary branch-based dependent PRs using safe repository APIs.

## Reusable workflow

Claude Code PR reviews can use the bundled reusable workflow:

```yaml
jobs:
  claude-code-review:
    permissions:
      contents: read
      pull-requests: write
      id-token: write
      actions: read
    uses: dceoy/pr-loop/.github/workflows/claude-code-review.yml@66193c0383663b48ea144b438d7dd4a42e02b6e2 # v1.1.5
    secrets:
      CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
      GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
```

The reusable workflow runs a **single Claude Code Action**, invoking the pinned
`pr-review` skill once for a frozen pull request head. `pr-review` looks for an
already available security review skill, either built-in or third-party. It may
invoke one compatible skill as optional supplemental discovery, then validates
and deduplicates any findings before publishing a single verified GitHub
`COMMENT` review.

If no suitable security review skill is available, or the runtime cannot invoke
one, `pr-review` continues on its own (including its normal security review
lens). It does not install additional security skills or represent a skipped
scan as completed. When an invoked scan fails, `pr-review` follows its
fail-closed contract instead of silently treating the result as clean.

The workflow keeps broad caller-configured Claude Code permissions and relies
on the selected skill to honor the review-only instructions; it does **not**
enforce a separate read-only security sandbox. A separate GitHub API check
after the action independently requires exactly one new `COMMENT` review for
the frozen head, failing the workflow if publication is missing. The client
agent chooses how to execute optional security discovery; a Skill's presence
or successful completion is not guaranteed. The workflow runtime holds
publication credentials, and its default `claude-args` permit only `git`/`gh`
commands, so it is not a secret-less runtime for reproducing findings by
execution; its findings stay at the `cited` or `traced` evidence level, and any
`critical` or `high` finding is published as `medium`.

## Releases

The [release workflow](.github/workflows/release.yml) runs on Mondays at
09:15 JST and can also be dispatched manually on `main`. It uses the shared
[gha-for-devops GitHub Release workflow](https://github.com/dceoy/gha-for-devops/blob/main/.github/workflows/github-release.yml).

Scheduled runs publish only when `skills/` or the reusable Claude review
workflow has changed since the latest stable release. Feature or breaking-change
commits receive a minor version bump; other eligible changes receive a patch
bump. Manual dispatch supports major, minor, or patch releases.

Release tags are the SemVer source of truth; this private skills repository
does not publish an npm package. The shared release workflow revalidates the
`main` commit before publishing. When a release tag is emitted, the separate
agent-skill packaging job attaches ZIP archives to that release. CI checks
run independently and are not release workflow prerequisites.

## Usage

```text
Implement https://github.com/OWNER/REPO/issues/123 with issue-to-pr
Implement "<task, bug fix, or refactor request>" with task-to-pr
Open a PR for my local changes with task-to-pr
Implement https://github.com/OWNER/REPO/issues/123 with pr-loop
Implement "<task or local changes>" with pr-loop
Implement https://github.com/OWNER/REPO/issues/123 and #124 as reviewable stacked PRs with pr-loop
Run pr-loop on https://github.com/OWNER/REPO/pull/456  # review/triage bounds are optional
Review https://github.com/OWNER/REPO/pull/456 with pr-review
Triage https://github.com/OWNER/REPO/pull/456 with pr-feedback-triage
```

See each linked `SKILL.md` for its standalone contract and `skills/pr-loop/SKILL.md` for composite orchestration.

## Background

`pr-loop` is an agent-native rewrite of the former [`oracle-pr-loop`](https://github.com/dceoy/oracle-pr-loop) workflow without Oracle, browser automation, fixed-model, or nested coding-agent CLI dependencies.
