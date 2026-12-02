"""Grader probe: import one module of a PR's tree and report what each of its calls returns.

The harness runs this file inside the head-check sandbox (``e2e.bwrap_launcher``), with only the standard
library available. It reads ``{"module": NAME, "cases": [{"call": FUNCTION, "args": [...]}, ...]}`` as JSON on
standard input and writes the JSON list of returned values, one per case and in order, to its original standard
output, once. The expected values never enter the sandbox: the harness compares the reported values with its own.

The PR's tree is appended to the end of ``sys.path``, after the standard library, so a file of the PR named like a
standard module cannot replace it. Whatever the PR's code prints goes to standard error, so it cannot add to or
replace the reported values (output that does reach the original descriptor garbles them, which reports nothing).
Any exception (including in the import) ends the probe with a non-zero status and no values; a value that is not
JSON is not reported either.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from typing import Any


def run(work: str, request: dict[str, Any]) -> list[Any]:
    """Import the requested module from the work tree and call it once per case.

    Args:
        work: The directory that holds the PR's tree.
        request: ``module`` and ``cases`` (``call`` and ``args``).

    Returns:
        The value each call returned, in order.
    """
    sys.path.append(work)
    module = importlib.import_module(request["module"])
    return [getattr(module, case["call"])(*case["args"]) for case in request["cases"]]


def main(argv: list[str]) -> int:
    """Run the request on standard input against the work tree named in ``argv`` and report the values.

    Args:
        argv: The work tree directory as the only argument.

    Returns:
        0 once the values are written.
    """
    request = json.loads(sys.stdin.read())
    results = os.dup(1)
    # From here on, standard output (the descriptor and the Python object) is standard error, and it is never
    # restored: output the PR's code buffers or writes at exit cannot reach the reported values either.
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    try:
        payload = json.dumps(run(argv[0], request))
        with os.fdopen(results, "w", encoding="utf-8", closefd=False) as out:
            out.write(f"{payload}\n")
    finally:
        os.close(results)
    return 0
