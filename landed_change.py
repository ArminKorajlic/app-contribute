"""Tell whether a commit's change is still in a later revision.

`git apply --reverse` needs the old context to match, so it calls an edit to a
neighbouring line a revert. A second diff against the later revision is no
better: git may pair a restored line with an identical one elsewhere. So this
takes only the commit's own hunks and counts exact line sequences:

- new lines must still follow the line before them, or precede the line after
  them, in a pairing the commit itself created;
- a pure removal must leave none of its lines more frequent than the commit did,
  and must not have them back beside either neighbour;
- a deleted file must still be absent.

Strict on purpose: whatever this cannot prove counts as gone.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

# Runs git with these arguments: stdout, or None when the command failed.
Git = Callable[[list[str]], "str | None"]
# A file's lines between two `None` sentinels, so line numbers are indexes.
Lines = list["str | None"]

_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
# Plumbing, so the user's diff settings cannot reshape the hunks.
_DIFF_TREE = ["--literal-pathspecs", "diff-tree", "-r", "--no-renames"]


@dataclass(frozen=True)
class _Hunk:
    start: int  # first added line, or the line after the gap a removal left
    added: list[str]
    removed: list[str]


def _hunks(diff: str) -> list[_Hunk]:
    hunks: list[_Hunk] = []
    for line in diff.split("\n"):
        header = _HUNK_HEADER.match(line)
        if header:
            start = int(header[1]) + (header[2] == "0")
            hunks.append(_Hunk(start, [], []))
        elif hunks and line.startswith("-"):
            hunks[-1].removed.append(line[1:])
        elif hunks and line.startswith("+"):
            hunks[-1].added.append(line[1:])
    return hunks


def _lines(git: Git, revision: str, path: str) -> Lines | None:
    text = git(["cat-file", "blob", f"{revision}:{path}"])
    if text is None:
        return None
    return [None, *text.removesuffix("\n").split("\n"), None] if text else [None, None]


def _count(lines: Lines, block: Lines) -> int:
    size = len(block)
    return sum(lines[i:i + size] == block for i in range(len(lines) - size + 1))


def _holds(hunk: _Hunk, before: Lines, landed: Lines, target: Lines) -> bool:
    """Is this hunk of the `before` -> `landed` commit still true of `target`?"""
    previous = landed[hunk.start - 1]
    following = landed[hunk.start + len(hunk.added)]
    if hunk.added:
        return any(
            _count(landed, pairing) > _count(before, pairing)
            and _count(target, pairing) >= _count(landed, pairing)
            for pairing in ([previous, *hunk.added], [*hunk.added, following])
        )
    none_came_back = all(
        _count(target, [line]) <= _count(landed, [line]) for line in hunk.removed
    )
    return none_came_back and all(
        _count(target, pairing) <= _count(landed, pairing)
        for pairing in ([previous, *hunk.removed], [*hunk.removed, following])
    )


def _path_intact(git: Git, commit: str, target: str, status: str, path: str) -> bool:
    if status == "D":
        return git(["--literal-pathspecs", "ls-tree", target, "--", path]) == ""
    patch = [*_DIFF_TREE, "-p", "--unified=0"]
    later = git([*patch, commit, target, "--", path])
    if later == "":
        return True
    parent = f"{commit}^"
    hunks = _hunks(git([*patch, parent, commit, "--", path]) or "")
    # A binary, empty-file or mode change leaves no lines to compare.
    if later is None or not hunks or "\nold mode " in later:
        return False
    before = [None, None] if status == "A" else _lines(git, parent, path)
    landed = _lines(git, commit, path)
    current = _lines(git, target, path)
    if before is None or landed is None or current is None:
        return False
    return all(_holds(hunk, before, landed, current) for hunk in hunks)


def change_intact(git: Git, commit: str, target: str) -> bool:
    """True when what `commit` changed against its parent still holds at `target`."""
    output = git([*_DIFF_TREE, "--name-status", "-z", f"{commit}^", commit])
    if not output:
        return False
    fields = output.rstrip("\0").split("\0")
    return all(
        _path_intact(git, commit, target, status, path)
        for status, path in zip(fields[::2], fields[1::2])
    )
