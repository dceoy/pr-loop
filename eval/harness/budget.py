#!/usr/bin/env python3
"""Track the byte size of the distributed skill prose against per-file budgets.

The report (``eval/skill-bytes.json``) lists every ``skills/**/*.md`` file with its size in bytes and its budget,
and the total. It is committed, so a change that grows or shrinks the prose shows the new sizes in review.

Subcommands:
  write  regenerate the report from the files: sizes are measured again, existing budgets are kept, and a new
         file gets its current size as its budget
  check  fail (exit 1) when the report is stale (a size, a file, or the total differs from the tree) or when a
         file or the total is over its budget

A budget is raised only by editing the report by hand, in the change that needs the room, so growth is a
decision a reviewer sees rather than a side effect.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, cast

# JSON-shaped values are dynamic by nature; the alias names the intent at each use.
JsonObject = dict[str, Any]

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "eval" / "skill-bytes.json"
PATTERN = "skills/**/*.md"


def measure(root: Path = ROOT) -> dict[str, int]:
    """Return the size in bytes of every skill prose file, keyed by its repository-relative POSIX path, sorted.

    Returns:
        The sizes.
    """
    return {path.relative_to(root).as_posix(): path.stat().st_size for path in sorted(root.glob(PATTERN))}


def build(sizes: dict[str, int], previous: JsonObject | None = None) -> JsonObject:
    """Return the report for the measured sizes, keeping each budget of a previous report.

    A file without a budget gets its current size; the total's budget is kept, or the sum of the file budgets.

    Returns:
        ``files`` (``bytes`` and ``budget`` per path) and ``total`` (the same for the sum).
    """
    old_files = cast("JsonObject", (previous or {}).get("files", {}))
    files = {
        path: {"bytes": size, "budget": cast("JsonObject", old_files.get(path, {})).get("budget", size)}
        for path, size in sizes.items()
    }
    old_total = cast("JsonObject", (previous or {}).get("total", {}))
    total_budget = old_total.get("budget", sum(entry["budget"] for entry in files.values()))
    return {"files": files, "total": {"bytes": sum(sizes.values()), "budget": total_budget}}


def problems(report: JsonObject, sizes: dict[str, int]) -> list[str]:
    """Return why a committed report does not describe the tree, or which budgets the tree exceeds.

    Returns:
        One message per problem; empty when the report is current and every size is within its budget.
    """
    if report != build(sizes, report):
        found = ["the report is stale; run `python3 eval/harness/budget.py write` and commit eval/skill-bytes.json"]
    else:
        found = []
    files = cast("JsonObject", report.get("files", {}))
    for path, size in sizes.items():
        budget = cast("JsonObject", files.get(path, {})).get("budget", size)
        if size > budget:
            found.append(f"{path} is {size} bytes, over its budget of {budget} (+{size - budget})")
    total, budget = sum(sizes.values()), cast("JsonObject", report.get("total", {})).get("budget", 0)
    if total > budget:
        found.append(f"skills/ prose is {total} bytes in total, over its budget of {budget} (+{total - budget})")
    return found


def load(path: Path = REPORT) -> JsonObject | None:
    """Return the committed report, or ``None`` when there is none yet.

    Returns:
        The decoded report.
    """
    return cast("JsonObject", json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else None


def main(argv: list[str] | None = None, root: Path = ROOT, report_path: Path = REPORT) -> int:
    """Run ``write`` or ``check``.

    Returns:
        0 on success, 1 when ``check`` finds a problem.
    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("write", "check"))
    args = parser.parse_args(argv)
    sizes, previous = measure(root), load(report_path)
    if args.command == "write":
        report = build(sizes, previous)
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        total = cast("JsonObject", report["total"])
        sys.stdout.write(
            f"wrote {report_path.name}: {len(sizes)} files, {total['bytes']} of {total['budget']} bytes" + "\n"
        )
        return 0
    found = problems(previous or {}, sizes)
    for problem in found:
        sys.stderr.write(f"{problem}\n")
    return 1 if found else 0


if __name__ == "__main__":  # pragma: no cover - process entry point; main() is tested directly
    sys.exit(main())
