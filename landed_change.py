"""Tell whether a commit's change is still in a later revision.

`git apply --reverse` needs the old context to match, so it cannot tell a
reverted change from an edit to a neighbouring line. This compares only the
lines themselves: the change is gone when, at the same place, the later revision
lacks a line the commit added or has back a line it removed. Anything that cannot
be compared that way (binary, mode change, unreadable history) counts as gone.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

# Runs git with these arguments: stdout, or None when the command failed.
Git = Callable[[list[str]], "str | None"]

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# Plumbing, so the user's diff settings cannot reshape the hunks.
_DIFF_TREE = ["--literal-pathspecs", "diff-tree", "-r", "--no-renames"]


@dataclass(frozen=True)
class _Hunk:
    before: tuple[int, int]
    after: tuple[int, int]
    removed: set[str] = field(default_factory=set)
    added: set[str] = field(default_factory=set)


def _span(start: str, count: str | None) -> tuple[int, int]:
    """Half-open line range; an empty side is the gap after line `start`."""
    length = int(count or 1)
    first = int(start) + (length == 0)
    return first, first + length


def _hunks(diff: str) -> list[_Hunk]:
    hunks: list[_Hunk] = []
    for line in diff.split("\n"):
        header = _HUNK_HEADER.match(line)
        if header:
            hunks.append(_Hunk(_span(header[1], header[2]), _span(header[3], header[4])))
        elif hunks and line.startswith("-"):
            hunks[-1].removed.add(line[1:])
        elif hunks and line.startswith("+"):
            hunks[-1].added.add(line[1:])
    return hunks


def _missing(later: _Hunk, landed: _Hunk) -> bool:
    """Does `later` (target -> commit) show a part of `landed` gone from target?

    Both diffs end at the commit, so their `after` ranges share line numbers and
    an exact revert yields the very same hunk as the landed one.
    """
    # Adjacent counts: a restored line can share a hunk with its neighbour's edit.
    touching = later.after[0] <= landed.after[1] and landed.after[0] <= later.after[1]
    return touching and bool(later.added & landed.added or later.removed & landed.removed)


def _path_intact(git: Git, commit: str, target: str, path: str) -> bool:
    patch = [*_DIFF_TREE, "-p", "--unified=0"]
    later = git([*patch, target, commit, "--", path])
    if later is None:
        return False
    if not later:
        return True
    landed_hunks = _hunks(git([*patch, f"{commit}^", commit, "--", path]) or "")
    later_hunks = _hunks(later)
    if not landed_hunks or not later_hunks or "\nold mode " in later:
        return False
    return not any(_missing(new, old) for new in later_hunks for old in landed_hunks)


def change_intact(git: Git, commit: str, target: str) -> bool:
    """True when what `commit` changed against its parent still holds at `target`."""
    names = git([*_DIFF_TREE, "--name-only", "-z", f"{commit}^", commit])
    if not names:
        return False
    return all(
        _path_intact(git, commit, target, path) for path in names.split("\0") if path
    )
