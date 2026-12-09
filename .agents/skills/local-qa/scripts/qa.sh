#!/usr/bin/env bash

set -euox pipefail
cd "$(git rev-parse --show-toplevel)"

COOLDOWN_DAYS=1
export UV_EXCLUDE_NEWER="${COOLDOWN_DAYS} days"
export NPM_CONFIG_MIN_RELEASE_AGE="${COOLDOWN_DAYS}"
export PNPM_CONFIG_MINIMUM_RELEASE_AGE=$((COOLDOWN_DAYS * 24 * 60))

# Duplicated constants and result vocabulary
python3 .agents/skills/local-qa/scripts/check-consistency.py --self-test
python3 .agents/skills/local-qa/scripts/check-consistency.py
python3 .agents/skills/local-qa/scripts/check-model-impact.py --self-test

# Byte budgets of the skill prose (regenerate eval/skill-bytes.json with `python3 eval/harness/budget.py write`)
python3 eval/harness/budget.py check

# E2E scenario definitions and offline harness self-test
python3 eval/harness/e2e.py validate
uv run --group dev pytest

# Markdown
pnpm dlx oxfmt --write '**/*.md'
if [[ -f .markdownlint-cli2.jsonc ]]; then
  git ls-files -z -- '*.md' '*.mdx' | xargs -0 -t pnpm dlx markdownlint-cli2 --fix --config .markdownlint-cli2.jsonc
else
  printf '{"config":{"MD013":false}}' > .markdownlint-cli2.jsonc
  set +e
  git ls-files -z -- '*.md' '*.mdx' | xargs -0 -t pnpm dlx markdownlint-cli2 --fix --config .markdownlint-cli2.jsonc
  markdownlint_exit_code="${?}"
  set -e
  rm -f .markdownlint-cli2.jsonc
  [[ "${markdownlint_exit_code}" -eq 0 ]] || exit "${markdownlint_exit_code}"
fi

# GitHub Actions
uvx zizmor --fix=safe .github/workflows
git ls-files -z -- '.github/workflows/*.yml' | xargs -0 -t actionlint
git ls-files -z -- '.github/workflows/*.yml' | xargs -0 -t uvx yamllint -d '{"extends": "relaxed", "rules": {"line-length": "disable"}}'
uvx checkov --framework=all --output=github_failed_only --directory=.
