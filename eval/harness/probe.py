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
name, each of its parts is looked up in the tree only (before the code of the package that holds it runs), and every
file and package directory found, after resolving symbolic links, must lie inside the tree, and a module with neither
is refused (``load``), so no other module of the interpreter can be named or reached through a link. A submodule that
its package's code imported first is reused only when its spec has the requested name and the real, existing file
and directories that the lookup found. The tree is also appended to the end of ``sys.path``, after the standard
library, so that the module can import the tree's other modules while a file of the PR named like a standard module
cannot replace it.

Limit: the PR's code runs in the same interpreter as the probe, so everything the probe reads after that code ran
(``sys.modules``, a module's ``__spec__``, and the module object itself) is data that code can write. The checks above
tie the reused module's metadata to the file that the name finds in the tree; they cannot prove that a module object
carrying that metadata was really executed from that file.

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
from pathlib import Path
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


def _origin(spec: ModuleSpec) -> list[str]:
    """Return the module's file as a one-element list, or an empty list when it has none."""
    return [spec.origin] if spec.has_location and spec.origin else []


def _where(spec: ModuleSpec | None) -> tuple[list[str], list[str]] | None:
    """Return the real file and the real package directories of a spec as found now, or ``None`` without a spec.

    The package directories are copied at once: a namespace package recomputes them from its parent's ``__path__``,
    which the parent's code can change later.
    """
    if spec is None:
        return None
    return [os.path.realpath(path) for path in _origin(spec)], sorted(os.path.realpath(p) for p in _locations(spec))


def _find(qualified: str, search: list[str]) -> tuple[ModuleSpec | None, tuple[list[str], list[str]] | None]:
    """Look a module up in the given directories only and note where it was found (``_where``) at once.

    Returns:
        The spec (``None`` when the module is not there) and its real file and package directories.
    """
    spec = importlib.machinery.PathFinder.find_spec(qualified, search)
    return spec, _where(spec)


def _check_location(root: str, qualified: str, spec: ModuleSpec) -> list[str]:
    """Return the search locations of a module found in the tree, refusing any file or directory outside it.

    Raises:
        ImportError: The module has neither a file nor a package directory (a built-in or frozen module, or a bare
            spec, planted in ``sys.modules``), or its file or one of its package directories resolves outside the tree.
    """
    locations = _locations(spec)
    paths = [*_origin(spec), *locations]
    if not paths:
        msg = f"{qualified} has no file or package directory in the tree"
        raise ImportError(msg, name=qualified)
    if outside := [path for path in paths if not inside(root, path)]:
        msg = f"{qualified} resolves outside the tree: {outside}"
        raise ImportError(msg, name=qualified)
    return locations


def _check_reused(
    root: str, qualified: str, spec: ModuleSpec | None, expected: tuple[list[str], list[str]] | None
) -> list[str]:
    """Return the search locations of a submodule that its package's code imported, if it is the one the name names.

    Args:
        root: The resolved directory of the tree.
        qualified: The requested dotted name.
        spec: The ``__spec__`` of the module found in ``sys.modules``.
        expected: Where the name was found in the tree before the package's code ran (``_where``), or ``None`` when
            it was not found there.

    Returns:
        The package directories found before the package's code ran.

    Raises:
        ImportError: The module has no spec, has no location or one outside the tree, names another module, or is not
            where the name was found in the tree (or that file or directory no longer exists).
    """
    if spec is None:
        msg = f"{qualified} has no import spec"
        raise ImportError(msg, name=qualified)
    _check_location(root, qualified, spec)
    files, directories = _where(spec) or ([], [])
    if (
        spec.name != qualified
        or expected != (files, directories)
        or not all(Path(path).is_file() for path in files)
        or not all(Path(path).is_dir() for path in directories)
    ):
        msg = f"{qualified} in sys.modules ({spec.name} at {[*files, *directories]}) is not the module of the tree"
        raise ImportError(msg, name=qualified)
    return directories


def load(work: str, name: str) -> ModuleType:
    """Import a module of the work tree, each package of its dotted name first, looking nowhere but in the tree.

    Each part of the name is looked up before the code of the package that holds it runs, in the package directories
    found the same way, so code that changes a ``__path__`` cannot move the search. A submodule that the package's code
    already imported is reused (imported once, the same object the package holds) only when its spec has the requested
    name and the same real, existing file and directories that the lookup found; anything else in ``sys.modules`` under
    that name is refused.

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
    spec, expected = _find(parts[0], [work])
    parent: ModuleType | None = None
    for depth, part in enumerate(parts, start=1):
        qualified = ".".join(parts[:depth])
        loaded = sys.modules.get(qualified) if parent is not None else None
        if loaded is not None:  # imported by the parent package's own code
            search, module, fresh, loader = (
                _check_reused(root, qualified, loaded.__spec__, expected),
                loaded,
                False,
                None,
            )
        elif spec is None:
            raise ModuleNotFoundError(qualified, name=qualified)
        else:
            # The loader is read before module_from_spec, which gives a namespace package one that runs nothing.
            search, fresh, loader = _check_location(root, qualified, spec), True, spec.loader
            module = importlib.util.module_from_spec(spec)
        # The module is registered first: the lookup of a namespace child reads its parent's path from sys.modules.
        if fresh:
            sys.modules[qualified] = module
        # The next part is looked up now, before any code of this module runs.
        spec, expected = _find(f"{qualified}.{parts[depth]}", search) if depth < len(parts) else (None, None)
        if fresh and loader is not None:  # None for a namespace package, which has no code to run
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
