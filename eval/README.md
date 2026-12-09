# Skill prose byte budgets

This directory holds maintainer-side checks of the skill prose. It is outside `skills/`, so the distributed skill package is unaffected.

`skill-bytes.json` lists every `skills/**/*.md` file with its size in bytes and its budget, and the total. Regenerate it after any prose change and commit it with the change, so the new sizes show in review:

```sh
python3 eval/harness/budget.py write   # measure again; keeps existing budgets, a new file gets its size
python3 eval/harness/budget.py check   # qa.sh and CI: fails when the report is stale or a budget is exceeded
```

Budgets start at the current sizes. A budget is raised only by editing `skill-bytes.json` by hand in the change that needs the room, so growth is a decision a reviewer sees, not a side effect; a pruned clause lowers the size, and its budget can be lowered with it.
