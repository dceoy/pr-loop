#!/usr/bin/env python3
"""Pre-registered clause ablation of one skill prose file, judged with the blinded, repeated E2E trials.

A plan (``eval/ablations/<name>.json``) names one Markdown file under ``skills/`` by its normalized relative path,
the scenarios and the number of trials (at least 2) that judge it, and every clause of that file, each with its exact
text and the hypothesis of what it changes. A full pass covers the whole file: every prose line (outside headings
and fenced code) belongs to a clause. A clause that no registered scenario exercises (its behaviour is never set up
or never scored) carries ``unexercised``, the reason why, so its passing trials cannot prune it.

Subcommands:
  check    validate a plan against the tree: every clause occurs exactly once, clauses do not overlap, and together
           they cover every prose line of the file
  prepare  write the agent homes of the pass into a directory: ``baseline`` (the skills as they are) and one home
           per clause with only that clause removed (or replaced by its ``replacement``), then print the paired
           ``e2e.py run`` command of each clause
  decide   read each clause's ``trials.json`` from a results directory and record a keep/prune decision per clause
           with its trial evidence

Decision rule, fixed before any run. Evidence counts only when it is the registered run: run on the skill trees the
current plan prepares (the baseline and variant fingerprints in ``trials.json`` match the tree and the clause's
ablation as they are now, so a revised replacement or skill file needs a new run), exactly the planned scenarios, each
arm of each with exactly the planned number of trials, and every trial completed (``pass`` or ``fail``; a harness
``error`` is inconclusive and needs a completed replacement trial). Otherwise the clause is undecided, whatever the
passes show.
  keep       removing the clause lowered the passing trials of at least one scenario (a measured effect)
  prune      the clause is not ``unexercised``, the baseline passed every trial in every scenario (so a scenario
             could show harm), and the variant passed as many trials as the baseline in each
  undecided  anything else (evidence that is not the registered run, an unexercised clause, or an unstable
             baseline): neither kept for a measured effect nor pruned, and the clause stays
  pending    no results for the clause yet
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import shutil
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, cast

from fingerprint import tree_fingerprint
from scenario import SCENARIO_ID_RE, load_all

if TYPE_CHECKING:
    from result import JsonObject

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / "skills"
MIN_TRIALS = 2
BASELINE = "baseline"
ARMS = ("baseline", "variant")
COMPLETED = frozenset({"pass", "fail"})
LIST_MARKER_RE = re.compile(r"^(?:[-*+]|[0-9]+[.)])(?:\s+|$)")


def prose_lines(text: str) -> list[str]:
    """Return the prose of a Markdown text that a full pass must cover: each line outside headings and fenced code.

    A list marker and surrounding whitespace are not prose, and blank lines are left out.

    Returns:
        The stripped prose lines, in order.
    """
    lines: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and not line.startswith("#") and (prose := LIST_MARKER_RE.sub("", line.strip())):
            lines.append(prose)
    return lines


def ablate(text: str, clause: str, replacement: str = "") -> str:
    """Return the text with its one occurrence of a clause removed, or replaced, keeping the Markdown tidy.

    Removing a sentence drops one of the spaces around it; removing a whole line (a paragraph or a list item) drops
    its line end too, and no more than one blank line is left between blocks.

    Returns:
        The ablated text.
    """
    start = text.index(clause)
    before, after = text[:start], text[start + len(clause) :]
    if not replacement:
        if before.endswith(" ") and (after.startswith((" ", "\n")) or not after):
            before = before.rstrip(" ")
        elif after.startswith(" "):
            after = after.lstrip(" ")
        if before.endswith("\n") and after.startswith("\n"):
            after = after[1:]
    return re.sub(r"\n{3,}", "\n\n", before + replacement + after)


def plan_problems(plan: JsonObject, root: Path | None = None) -> list[str]:
    """Return why a plan cannot run a full, pre-registered pass over its file.

    Returns:
        One message per problem; empty when the plan is valid against the tree.
    """
    found: list[str] = []
    root = root or ROOT
    if (target := skill_target(plan.get("file"))) is None or (path := _confined(root / "skills", target)) is None:
        return [f"file must be a skill prose file under skills/, got {plan.get('file')!r}"]
    if not path.is_file():
        return [f"file must be a skill prose file under skills/, got {plan.get('file')!r}"]
    if not isinstance(plan.get("trials"), int) or plan["trials"] < MIN_TRIALS:
        found.append(f"trials must be an integer of at least {MIN_TRIALS}: no clause is judged on a single trial")
    known = {scenario["id"] for scenario in load_all()}
    scenarios = plan.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios or not set(cast("list[str]", scenarios)) <= known:
        found.append(f"scenarios must be a non-empty list of scenario IDs among {sorted(known)}")
    text = path.read_text(encoding="utf-8")
    clauses = cast("list[JsonObject]", plan.get("clauses") or [])
    ids: list[object] = [clause.get("id") for clause in clauses]
    for clause in clauses:
        found.extend(_clause_problems(clause, text, ids))
    spans = sorted(
        (text.index(c["text"]), text.index(c["text"]) + len(c["text"]), c["id"]) for c in clauses if _once(c, text)
    )
    found.extend(
        f"clauses {left} and {right} overlap"
        for (_, end, left), (start, _, right) in itertools.pairwise(spans)
        if start < end
    )
    rest = text
    for clause in clauses:
        if _once(clause, text):
            rest = rest.replace(clause["text"], "", 1)
    found.extend(f"no clause covers {line!r}" for line in prose_lines(rest))
    return found


def skill_target(file: object) -> PurePosixPath | None:
    """Return a plan's ``file`` relative to ``skills/``, when it is a normalized relative Markdown path below it.

    Returns:
        The path below ``skills/``, or None for an absolute path, one with ``.``, ``..``, or empty components, one
        outside ``skills/``, or one that does not name a ``.md`` file.
    """
    if not isinstance(file, str) or "\\" in file:
        return None
    path = PurePosixPath(file)
    parts = file.split("/")
    if path.is_absolute() or any(part in {"", ".", ".."} for part in parts) or str(path) != file:
        return None
    if parts[0] != "skills" or len(parts) == 1 or path.suffix != ".md":
        return None
    return path.relative_to("skills")


def _confined(skills: Path, target: PurePosixPath) -> Path | None:
    """Return ``skills / target`` when, with links resolved, it stays beneath the resolved ``skills`` root."""
    path = skills / target
    if not path.resolve().is_relative_to(skills.resolve()):
        return None
    return path


def _once(clause: JsonObject, text: str) -> bool:
    return isinstance(clause.get("text"), str) and bool(clause["text"]) and text.count(clause["text"]) == 1


def _clause_problems(clause: JsonObject, text: str, ids: list[object]) -> list[str]:
    name = clause.get("id")
    found: list[str] = []
    if not isinstance(name, str) or not SCENARIO_ID_RE.fullmatch(name) or name == BASELINE:
        found.append(f"clause id {name!r} must be lower-case letters, digits, and inner hyphens, and not {BASELINE}")
    elif ids.count(name) > 1:
        found.append(f"clause id {name} is used more than once")
    if not _once(clause, text):
        found.append(f"clause {name}: its text must occur exactly once in the file")
    if not isinstance(clause.get("hypothesis"), str) or not clause["hypothesis"]:
        found.append(f"clause {name}: state the hypothesis before the pass runs")
    if "unexercised" in clause and (not isinstance(clause["unexercised"], str) or not clause["unexercised"]):
        found.append(f"clause {name}: unexercised must state why no registered scenario exercises the clause")
    return found


def prepare(plan: JsonObject, into: Path, skills: Path | None = None) -> list[str]:
    """Write the baseline home and one ablated home per clause, and return the paired run command of each clause.

    Returns:
        One ``e2e.py run`` command per clause; ``OWNER`` and ``AGENT-CMD`` are for the operator to fill in.

    Raises:
        ValueError: If the plan's file is not a normalized relative Markdown path that stays beneath the skills
            root, or its ablated copy would land outside a home's skills tree.
    """
    skills = skills or SKILLS
    if (target := skill_target(plan["file"])) is None or (source := _confined(skills, target)) is None:
        msg = f"file must be a skill prose file under skills/, got {plan['file']!r}"
        raise ValueError(msg)
    text = source.read_text(encoding="utf-8")
    shutil.copytree(skills, into / BASELINE / ".claude" / "skills")
    scenarios = " ".join(f"--scenario {scenario}" for scenario in plan["scenarios"])
    commands: list[str] = []
    for clause in cast("list[JsonObject]", plan["clauses"]):
        home = into / clause["id"]
        shutil.copytree(skills, home / ".claude" / "skills")
        variant = ablate(text, clause["text"], clause.get("replacement", ""))
        if (destination := _confined(home / ".claude" / "skills", target)) is None:
            msg = f"the ablated {plan['file']} would be written outside {home / '.claude' / 'skills'}"
            raise ValueError(msg)
        destination.write_text(variant, encoding="utf-8")
        commands.append(
            f"python3 eval/harness/e2e.py run --owner OWNER --agent-cmd AGENT-CMD --save-transcripts"
            f" --trials {plan['trials']} {scenarios} --agent-home {into / BASELINE} --variant-home {home}"
            f" --out RESULTS/{clause['id']}"
        )
    return commands


def fingerprints(plan: JsonObject, skills: Path | None = None) -> dict[str, JsonObject]:
    """Return the skill-tree fingerprints that ``prepare`` gives each clause's baseline and variant homes now.

    ``prepare`` copies the skills without keeping links (a link becomes a copy of what it leads to), so links in the
    source tree are followed here too, and the fingerprints equal those ``e2e.py`` records of the prepared homes.

    Returns:
        Per clause ID, the ``baseline`` and ``variant`` fingerprints (``fingerprint.tree_fingerprint``).
    """
    skills = skills or SKILLS
    target = cast("PurePosixPath", skill_target(plan["file"]))
    text = (skills / target).read_text(encoding="utf-8")
    baseline = tree_fingerprint(skills, follow_links=True)
    return {
        clause["id"]: {
            "baseline": baseline,
            "variant": tree_fingerprint(
                skills,
                {target.as_posix(): ablate(text, clause["text"], clause.get("replacement", ""))},
                follow_links=True,
            ),
        }
        for clause in cast("list[JsonObject]", plan["clauses"])
    }


def decide(plan: JsonObject, results: Path, skills: Path | None = None) -> JsonObject:
    """Apply the pre-registered decision rule to each clause's ``trials.json`` under ``results/<clause id>/``.

    Returns:
        The record: the plan's file, trials, and scenarios, and per clause its ``decision``, ``reason``, and the
        ``evidence`` it rests on: each scenario's baseline and variant outcomes, and, once the trials are the
        registered run, the ``skills`` fingerprints of the trees they ran on.
    """
    record: JsonObject = {key: plan[key] for key in ("file", "trials", "scenarios")}
    expected = fingerprints(plan, skills)
    decisions: JsonObject = {}
    for clause in cast("list[JsonObject]", plan["clauses"]):
        path = results / clause["id"] / "trials.json"
        if not path.is_file():
            decisions[clause["id"]] = {"decision": "pending", "reason": "no trials.json yet", "evidence": {}}
            continue
        trials = cast("JsonObject", json.loads(path.read_text(encoding="utf-8")))
        decisions[clause["id"]] = _decision(trials, plan, clause, expected[clause["id"]])
    record["clauses"] = decisions
    return record


def _decision(trials: JsonObject, plan: JsonObject, clause: JsonObject, expected: JsonObject) -> JsonObject:
    scenarios, planned = cast("list[str]", plan["scenarios"]), cast("int", plan["trials"])
    table = cast("JsonObject", trials.get("scenarios", {}))
    evidence: JsonObject = {
        scenario: {arm: entry[arm]["outcomes"] for arm in ARMS if arm in entry} for scenario, entry in table.items()
    }
    if reason := _other_trees(trials, expected) or _unregistered(trials, table, scenarios, planned):
        return {"decision": "undecided", "reason": reason, "evidence": evidence}
    passes = {s: {arm: cast("list[str]", evidence[s][arm]).count("pass") for arm in ARMS} for s in scenarios}
    evidence["skills"] = expected
    if hurt := sorted(s for s in scenarios if passes[s]["variant"] < passes[s]["baseline"]):
        return {
            "decision": "keep",
            "reason": f"removal lowered passing trials in {', '.join(hurt)}",
            "evidence": evidence,
        }
    if why := clause.get("unexercised"):
        reason = f"no registered scenario exercises the clause ({why}), so passing trials cannot prune it"
        return {"decision": "undecided", "reason": reason, "evidence": evidence}
    if unstable := sorted(s for s in scenarios if passes[s]["baseline"] != planned):
        reason = f"the baseline did not pass every trial of {', '.join(unstable)}, so harm could not show there"
        return {"decision": "undecided", "reason": reason, "evidence": evidence}
    return {"decision": "prune", "reason": "no scenario changed without the clause", "evidence": evidence}


def _other_trees(trials: JsonObject, expected: JsonObject) -> str | None:
    """Return why a ``trials.json`` did not run on the skill trees the plan prepares now, or None when it did."""
    recorded = trials.get("skills")
    recorded = cast("JsonObject", recorded) if isinstance(recorded, dict) else {}
    if differ := [arm for arm in ARMS if recorded.get(arm) != expected[arm]]:
        return (
            f"the {' and '.join(differ)} skill tree of these trials differs from what the plan prepares now; "
            "prepare and run the clause again"
        )
    return None


def _unregistered(trials: JsonObject, table: JsonObject, scenarios: list[str], planned: int) -> str | None:
    """Return why a ``trials.json`` is not the registered run, or None when it is.

    The run must be exactly the planned scenarios, each arm with exactly ``planned`` outcomes, all completed.
    """
    if trials.get("k") != planned:
        return f"{trials.get('k')!r} trial(s) per arm ran, not the {planned} registered"
    if set(table) != set(scenarios):
        missing, extra = sorted(set(scenarios) - set(table)), sorted(set(table) - set(scenarios))
        return "; ".join(
            [f"no results for {', '.join(missing)}"] * bool(missing)
            + [f"results for unregistered scenario(s) {', '.join(extra)}"] * bool(extra)
        )
    if unpaired := sorted(s for s in scenarios if not all(arm in table[s] for arm in ARMS)):
        return f"no paired results for {', '.join(unpaired)}"
    outcomes = {s: [_outcomes(cast("JsonObject", table[s][arm])) for arm in ARMS] for s in scenarios}
    if short := sorted(s for s in scenarios if any(o is None or len(o) != planned for o in outcomes[s])):
        return f"an arm of {', '.join(short)} does not hold the {planned} registered trials"
    if errored := sorted(s for s in scenarios if any(not set(o or []) <= COMPLETED for o in outcomes[s])):
        return f"a trial of {', '.join(errored)} did not complete (error); rerun it before deciding"
    return None


def _outcomes(arm: JsonObject) -> list[str] | None:
    value = arm.get("outcomes")
    return cast("list[str]", value) if isinstance(value, list) else None


def main(argv: list[str] | None = None) -> int:
    """Run ``check``, ``prepare``, or ``decide`` on a plan.

    Returns:
        0 on success, 1 when the plan is invalid.
    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("check", "prepare", "decide"))
    parser.add_argument("plan", type=Path)
    parser.add_argument("--into", type=Path, help="prepare: an absent directory for the agent homes")
    parser.add_argument("--results", type=Path, help="decide: the directory holding <clause id>/trials.json")
    parser.add_argument("--record", type=Path, help="decide: also write the record to this JSON file")
    args = parser.parse_args(argv)
    plan = cast("JsonObject", json.loads(args.plan.read_text(encoding="utf-8")))
    if found := plan_problems(plan):
        for problem in found:
            sys.stderr.write(f"{problem}\n")
        return 1
    if args.command == "check":
        sys.stdout.write(f"ok  {args.plan.name}: {len(plan['clauses'])} clauses cover {plan['file']}\n")
    elif args.command == "prepare":
        if args.into is None:
            parser.error("prepare needs --into")
        for command in prepare(plan, args.into):
            sys.stdout.write(command + "\n")
    else:
        if args.results is None:
            parser.error("decide needs --results")
        record = decide(plan, args.results)
        text = json.dumps(record, indent=2) + "\n"
        if args.record:
            args.record.write_text(text, encoding="utf-8")
        for name, entry in cast("JsonObject", record["clauses"]).items():
            sys.stdout.write(f"{entry['decision']:9s} {name}: {entry['reason']}\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - process entry point; main() is tested directly
    sys.exit(main())
