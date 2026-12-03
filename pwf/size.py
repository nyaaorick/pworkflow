"""The size of a PR: changed lines (added plus deleted) without tests, documentation, lock files and generated files.

A moved file counts only its edits. Rust keeps unit tests inside the source file, so lines from a `#[cfg(test)]` module
on (by convention the end of the file) are tests too."""
from __future__ import annotations

import re
from typing import Callable, Dict, Iterator, List, Set, Tuple

_LEFT_OUT = re.compile(
    r"(?:^|/)(?:tests?|__tests__|e2e|testdata|fixtures?|__snapshots__|__mocks__)/"          # test directories
    r"|(?:^|/)(?:test_[^/]*|conftest\.py|tests?\.rs|[^/]*[._-](?:test|tests|spec)\.[A-Za-z]+)$"   # test files
    r"|\.(?:md|mdx|rst|txt|adoc)$"                                                         # documentation
    r"|(?:^|/)(?:package-lock\.json|pnpm-lock\.yaml|go\.sum|[^/]*\.lock)$"                  # lock files
    r"|\.(?:snap|map|svg)$|\.min\.(?:js|css)$|(?:^|/)(?:dist|vendor|generated)/|\.generated\.", re.I)   # generated
_RUST_TESTS = re.compile(r"^[ \t]*#\[cfg\((?:all\()?test\b.*\]\s*(?:#\[.*\]\s*)*(?:pub(?:\([a-z]+\))?\s+)?mod\s+\w+\s*\{", re.M)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def counts(path: str) -> bool:
    return not _LEFT_OUT.search(path)


def numstat(text: str) -> Iterator[Tuple[str, int]]:
    """(path, changed lines) from `git diff --numstat -z -M`; a rename gives its new path, a binary file nothing."""
    fields = iter(text.split("\0"))
    for field in fields:
        parts = field.split("\t")
        if len(parts) != 3:
            continue
        path = parts[2]
        if not path:                                        # a rename: the old and new paths follow
            next(fields, "")
            path = next(fields, "")
        if parts[0] != "-":
            yield path, int(parts[0]) + int(parts[1])


def tests_from(source: str) -> int:
    """The first line of a Rust file's inline test module; past the end when it has none."""
    found = _RUST_TESTS.search(source)
    return source.count("\n", 0, found.start()) + 1 if found else 10 ** 9


def rust_test_lines(diff: str, wanted: Set[str], read: Callable[[str, str], str]) -> int:
    """Changed lines inside the inline test modules of the `wanted` files, from `git diff -U0 -M --no-prefix`.
    `read("old"|"new", path)` returns a file's text."""
    paths = {"old": "", "new": ""}
    starts = {"old": 10 ** 9, "new": 10 ** 9}
    out, body = 0, 0                                        # `body`: changed lines of the hunk still to come
    for line in diff.split("\n"):
        if body and line[:1] in ("+", "-"):
            body -= 1
            continue
        hunk = _HUNK.match(line)
        if hunk:
            old, n_old, new, n_new = (1 if x is None else int(x) for x in hunk.groups())
            body = n_old + n_new
            for first, n, side in ((old, n_old, "old"), (new, n_new, "new")):
                out += max(0, first + n - max(first, starts[side]))
        elif line.startswith("--- "):
            paths["old"] = line[4:].rstrip("\t")
        elif line.startswith("+++ "):
            paths["new"] = line[4:].rstrip("\t")
            ours = bool(wanted & set(paths.values()))
            for side, path in paths.items():
                starts[side] = tests_from(read(side, path)) if ours and path != "/dev/null" else 10 ** 9
    return out


def notes(prs: List, low: int, high: int) -> List[str]:
    """What plan-put tells the manager about the estimates in a plan. Advice only: nothing is refused."""
    out = []
    for p in prs:
        if p.main_fix:
            continue
        if not p.lines:
            out.append(f"{p.id}: no `lines` estimate")
        elif p.lines > high:
            out.append(f"{p.id}: about {p.lines} lines; if it has not started, split it by outcomes that can be verified "
                       f"alone (aim for {low}-{high})")
    small: Dict[str, List] = {}
    for p in prs:
        if p.group and p.lines and not p.main_fix:
            small.setdefault(p.group, []).append(p)
    for group, members in small.items():
        fitting, total = [], 0
        for p in sorted(members, key=lambda p: p.lines):
            if total + p.lines <= high:
                fitting, total = fitting + [p.id], total + p.lines
        if len(fitting) > 1:
            out.append(f"{', '.join(fitting)}: together about {total} lines in group {group}; those not started fit one PR")
    return out
