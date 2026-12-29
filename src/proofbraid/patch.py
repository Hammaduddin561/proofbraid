"""Split a multi-file patch into per-file proposal entries.

Accepts ``git diff``, ``git format-patch`` and plain ``diff -u`` output.
Hunks are consumed by their header counts, so a removed line that starts
with ``-- `` is never mistaken for a file header. Anything this cannot
represent exactly (deletions, renames, binaries, mode changes) raises
``ValueError`` instead of being dropped.
"""

from __future__ import annotations

import re

_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_UNSUPPORTED = {
    "deleted file mode ": "file deletion",
    "rename from ": "rename",
    "copy from ": "copy",
    "new mode ": "file mode change",
    "GIT binary patch": "binary change",
    "Binary files ": "binary change",
}


def _header_path(line: str, prefix: str) -> str:
    path = line[4:].split("\t", 1)[0].rstrip("\r\n")
    if path.startswith('"'):
        raise ValueError(f"quoted path is not supported: {path}")
    return path[2:] if path.startswith(prefix) else path


def split_patch(text: str) -> list[dict]:
    """Return ``[{"path", "diff"}]``; new empty files come back as ``edits``."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    entries: list[dict] = []
    empty_new: str | None = None  # new file whose section has no hunks so far
    section = ""

    def flush() -> None:
        nonlocal empty_new
        if empty_new is not None:
            entries.append({"path": empty_new, "edits": [{"old": "", "new": ""}]})
            empty_new = None

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("diff --git "):
            flush()
            # ``a/X b/X``: both halves are the same length without a rename.
            section = line[11:].rstrip("\r")
        elif section and line.startswith("new file mode "):
            if not line.startswith("new file mode 100"):
                raise ValueError(f"unsupported file type in patch: {section}")
            half = section[:(len(section) - 1) // 2]
            if half.startswith('"'):
                raise ValueError(f"quoted path is not supported: {half}")
            empty_new = half[2:] if half.startswith("a/") else half
        elif section and (what := next(
                (v for k, v in _UNSUPPORTED.items() if line.startswith(k)), None)):
            raise ValueError(f"{what} is not supported in a patch: {section}")
        elif (line.startswith("--- ") and i + 1 < len(lines)
              and lines[i + 1].startswith("+++ ")):
            old = _header_path(line, "a/")
            path = _header_path(lines[i + 1], "b/")
            if path == "/dev/null":
                raise ValueError(f"file deletion is not supported in a patch: {old}")
            empty_new = None
            start = i
            i += 2
            while i < len(lines) and (match := _HUNK.match(lines[i])):
                left = [int(n) if n is not None else 1 for n in match.groups()]
                i += 1
                while left[0] > 0 or left[1] > 0:
                    if i >= len(lines) or lines[i][:1] not in {" ", "+", "-", "\\"}:
                        raise ValueError(f"truncated hunk for {path}")
                    left[0] -= lines[i][0] in " -"
                    left[1] -= lines[i][0] in " +"
                    i += 1
                if left != [0, 0]:
                    raise ValueError(f"hunk counts do not match for {path}")
                if i < len(lines) and lines[i].startswith("\\ "):
                    i += 1
            if i == start + 2:
                raise ValueError(f"no hunks for {path}")
            entries.append({"path": path, "diff": "\n".join(lines[start:i]) + "\n"})
            continue
        elif _HUNK.match(line):
            raise ValueError(f"hunk without a file header: {line.strip()}")
        i += 1
    flush()
    if not entries:
        raise ValueError("no file changes found in the patch")
    return entries
