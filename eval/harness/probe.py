"""Grader probe: import one module of a PR's tree, make one call, and report what it returned.

The harness runs this file inside the head-check sandbox (``e2e.bwrap_launcher``), with only the standard
library available, once per case: the harness, not the probe, owns the list of cases and assembles their values,
so no single run of the PR's code (its import included) can report more than the one case it was started for. The
probe reads ``{"module": NAME, "call": FUNCTION, "args": [...], "nonce": TOKEN}`` as JSON on standard input and
writes ``{"nonce": TOKEN, "value": VALUE}`` to its original standard output, once, after the call returned. The
nonce is new for every run, and the harness accepts only an object that carries it, so text that the PR's code
writes to the result descriptor without it is not a result. The expected values never enter the sandbox: the
harness compares the reported values with its own.

The requested module is loaded from the PR's tree and from nowhere else: its name must be a dotted Python module
name, each of its parts is looked up in the tree only, and every file and package directory found, after resolving
symbolic links, must lie inside the tree, and a module with neither is refused (``load``), so no other module of
the interpreter can be named or reached through a link. The tree is also appended to the end of ``sys.path``, after
the standard library, so that the module can import the tree's other modules while a file of the PR named like a
standard module cannot replace it.

Whatever the PR's code prints goes to standard error, so it cannot add to or replace the reported value (output
that does reach the original descriptor garbles it, which reports nothing).
Any exception (including in the import) ends the probe with a non-zero status and no value; a value that is not
JSON is not reported either.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import re
import sys
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from importlib.machinery import ModuleSpec
    from types import ModuleType

MODULE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


def inside(root: str, path: str) -> bool:
    """Return whether a path, with every symbolic link resolved, is the resolved root or lies below it.

    Args:
        root: The resolved directory of the tree.
        path: The path to check.

    Returns:
        Whether the path's real location is inside the tree.
    """
    real = os.path.realpath(path)
    return os.path.commonpath([root, real]) == root


def _locations(spec: ModuleSpec) -> list[str]:
    """Return a copy of where a package's submodules are searched (empty for a plain module)."""
    return list(spec.submodule_search_locations or [])


def _check_location(root: str, qualified: str, spec: ModuleSpec | None) -> list[str]:
    """Return the search locations of a module found in the tree, refusing any file or directory outside it.

    Raises:
        ImportError: The module has neither a file nor a package directory (a built-in or frozen module, or a bare
            spec, planted in ``sys.modules``), or its file or one of its package directories resolves outside the tree.
    """
    if spec is None:
        msg = f"{qualified} has no import spec"
        raise ImportError(msg, name=qualified)
    locations = _locations(spec)
    paths = [*([spec.origin] if spec.has_location and spec.origin else []), *locations]
    if not paths:
        msg = f"{qualified} has no file or package directory in the tree"
        raise ImportError(msg, name=qualified)
    if outside := [path for path in paths if not inside(root, path)]:
        msg = f"{qualified} resolves outside the tree: {outside}"
        raise ImportError(msg, name=qualified)
    return locations


def load(work: str, name: str) -> ModuleType:
    """Import a module of the work tree, each package of its dotted name first, looking nowhere but in the tree.

    The search of each part uses the package directories found before the package's own code ran, so code that
    changes its ``__path__`` cannot move the search; a submodule that the package's code already imported is
    reused (imported once, the same object the package holds) when it, too, lies inside the tree.

    Args:
        work: The directory that holds the PR's tree.
        name: The dotted module name.

    Returns:
        The module.

    Raises:
        ValueError: The name is not a dotted Python module name.
        ModuleNotFoundError: A part of the name is not in the tree.
    """
    if MODULE_RE.fullmatch(name) is None:
        msg = f"not a module name: {name!r}"
        raise ValueError(msg)
    root = os.path.realpath(work)
    parts = name.split(".")
    search, parent = [work], None
    for depth, part in enumerate(parts, start=1):
        qualified = ".".join(parts[:depth])
        loaded = sys.modules.get(qualified) if parent is not None else None
        if loaded is not None:  # imported by the parent package's own code
            search, module = _check_location(root, qualified, loaded.__spec__), loaded
        else:
            spec = importlib.machinery.PathFinder.find_spec(qualified, search)
            if spec is None:
                raise ModuleNotFoundError(qualified, name=qualified)
            search = _check_location(root, qualified, spec)
            loader = spec.loader  # None for a namespace package, which has no code to run
            module = importlib.util.module_from_spec(spec)
            sys.modules[qualified] = module
            if loader is not None:
                loader.exec_module(module)
        if parent is not None:
            setattr(parent, part, module)
        parent = module
    return cast("ModuleType", parent)


def run(work: str, request: dict[str, Any]) -> object:
    """Import the requested module from the work tree and make the requested call.

    Args:
        work: The directory that holds the PR's tree.
        request: ``module``, ``call``, and ``args``.

    Returns:
        The value the call returned.
    """
    sys.path.append(work)
    module = load(work, request["module"])
    return getattr(module, request["call"])(*request["args"])


def main(argv: list[str]) -> int:
    """Run the request on standard input against the work tree named in ``argv`` and report the value.

    Args:
        argv: The work tree directory as the only argument.

    Returns:
        0 once the value is written.
    """
    request = json.loads(sys.stdin.read())
    nonce = request.pop("nonce")
    results = os.dup(1)
    # From here on, standard output (the descriptor and the Python object) is standard error, and it is never
    # restored: output the PR's code buffers or writes at exit cannot reach the reported value either.
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    try:
        payload = json.dumps({"nonce": nonce, "value": run(argv[0], request)})
        with os.fdopen(results, "w", encoding="utf-8", closefd=False) as out:
            out.write(f"{payload}\n")
    finally:
        os.close(results)
    return 0
