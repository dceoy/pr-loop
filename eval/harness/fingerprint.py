"""Content fingerprints of skill trees, binding repeated-trial evidence to the trees that produced it.

``e2e.py run`` records the fingerprint of each arm's ``.claude/skills`` tree in ``trials.json``, and
``ablation.py decide`` scores a clause only when those match the trees its current plan prepares.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

HOME_SKILLS = Path(".claude") / "skills"


def tree_fingerprint(root: Path, override: Mapping[str, str] | None = None, *, follow_links: bool = False) -> str:
    """Return the fingerprint of every file and link below ``root``, by relative path and content.

    By default links are not followed: a link counts by its target, as ``e2e.py`` copies a home with links kept as
    links. With ``follow_links``, a link counts as the file or directory it leads to, which is how
    ``shutil.copytree`` (without ``symlinks``) copies it, so the fingerprint of a source tree equals that of its copy.
    ``override`` replaces (or adds) files by POSIX path relative to ``root``, so the fingerprint of a tree that differs
    by one file can be computed without writing it.

    Returns:
        ``sha256:`` and the hex digest; directories without files do not count.
    """
    entries: dict[str, bytes] = {}
    for directory, dirs, files in os.walk(root, followlinks=follow_links):
        for name in [*dirs, *files]:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink() and not follow_links:
                entries[relative] = b"link\0" + str(path.readlink()).encode()
            elif path.is_file():
                entries[relative] = b"file\0" + path.read_bytes()
    for relative, text in (override or {}).items():
        entries[relative] = b"file\0" + text.encode()
    digest = hashlib.sha256()
    for relative in sorted(entries):
        digest.update(relative.encode() + b"\0" + hashlib.sha256(entries[relative]).digest())
    return f"sha256:{digest.hexdigest()}"


def home_fingerprint(home: str | Path | None) -> str | None:
    """Return the fingerprint of an agent home's skill tree (``<home>/.claude/skills``).

    Returns:
        The fingerprint, or None without a home or without a skill tree in it.
    """
    if home is None or not (skills := Path(home) / HOME_SKILLS).is_dir():
        return None
    return tree_fingerprint(skills)
