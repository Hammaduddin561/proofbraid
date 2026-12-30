"""Were the changed lines executed by the tests? Standard library only.

A passing suite says nothing about lines it never ran. After acceptance the
suite is run once more under a small tracer, so tracing can never change the
verdict of the acceptance run itself. Lines that only run in a subprocess
started by a test are not seen and count as missed.
"""

from __future__ import annotations

import ast
import difflib
import json
import secrets
from collections.abc import Callable
from pathlib import Path

from . import verify as verify_mod

_MARK = "PROOFBRAID-LINES"

# Runs in the child as ``python -c``. argv: nonce, JSON list of relative
# paths, module name, module arguments.
_TRACER = '''
import json, os, runpy, sys, threading
nonce, wanted, module = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3]
sys.argv = sys.argv[3:]
targets = {os.path.realpath(rel): rel for rel in wanted}
hits = {rel: set() for rel in wanted}
names = {}
def find(filename):
    if filename not in names:
        names[filename] = targets.get(os.path.realpath(filename))
    return names[filename]
if hasattr(sys, "monitoring"):
    mon = sys.monitoring
    tool = next(i for i in (mon.COVERAGE_ID, 3, 4) if mon.get_tool(i) is None)
    mon.use_tool_id(tool, "proofbraid")
    def on_line(code, line):
        rel = find(code.co_filename)
        if rel is not None:
            hits[rel].add(line)
        return mon.DISABLE
    mon.register_callback(tool, mon.events.LINE, on_line)
    mon.set_events(tool, mon.events.LINE)
else:
    def on_call(frame, event, arg):
        rel = find(frame.f_code.co_filename)
        if rel is None:
            return None
        seen = hits[rel]
        def on_line(frame, event, arg):
            if event == "line":
                seen.add(frame.f_lineno)
            return on_line
        return on_line
    threading.settrace(on_call)
    sys.settrace(on_call)
try:
    runpy.run_module(module, run_name="__main__", alter_sys=True)
finally:
    data = json.dumps({rel: sorted(lines) for rel, lines in hits.items()})
    sys.__stdout__.write("\\n@MARK@ %s %s\\n" % (nonce, data))
    sys.__stdout__.flush()
'''.replace("@MARK@", _MARK)


def _executable_lines(text: str) -> set[int]:
    """Lines that hold code, without docstrings and def/class headers.

    Importing a module runs every ``def`` line, so counting headers would
    make an untested function look partly tested.
    """
    tree = ast.parse(text)
    lines: set[int] = set()
    stack = [compile(tree, "<changed>", "exec")]
    while stack:
        code = stack.pop()
        lines.update(line for _, _, line in code.co_lines() if line)
        stack.extend(c for c in code.co_consts if hasattr(c, "co_lines"))
    scopes = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    for node in ast.walk(tree):
        if isinstance(node, scopes):
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            lines -= set(range(start, node.body[0].lineno))
        if isinstance(node, (*scopes, ast.Module)) and ast.get_docstring(
                node, clean=False) is not None:
            doc = node.body[0]
            lines -= set(range(doc.lineno, doc.end_lineno + 1))
    return lines


def changed_lines(old: str, new: str) -> set[int]:
    """Executable line numbers in ``new`` that the change added or edited."""
    try:
        code = _executable_lines(new)
    except (SyntaxError, ValueError):
        return set()
    matcher = difflib.SequenceMatcher(
        None, old.split("\n"), new.split("\n"), autojunk=False)
    return code & {
        line for tag, _, _, start, end in matcher.get_opcodes()
        if tag in {"insert", "replace"} for line in range(start + 1, end + 1)}


def _ranges(lines: set[int]) -> str:
    out: list[list[int]] = []
    for line in sorted(lines):
        if out and line == out[-1][1] + 1:
            out[-1][1] = line
        else:
            out.append([line, line])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


def traceable(args: list[str]) -> list[str]:
    """Test arguments with plugins that would escape or fight a tracer off."""
    return [*args, *(["--no-cov"] if "pytest_cov" in args else []),
            *(["-n0"] if "xdist" in args else [])]


def measure(root: Path, changed: dict[str, set[int]],
            run: Callable[[list[str]], tuple[int, str]] | None,
            tolerate_failures: bool = False) -> dict:
    """Run the suite in ``root`` traced, and score the changed lines.

    ``run`` executes a command in the chosen sandbox; None means the repo has
    no tests, so nothing was executed. ``percent`` is None when no changed
    line is executable or the measurement failed (then ``error`` is set).
    """
    changed = {rel: lines for rel, lines in changed.items() if lines}
    total = sum(map(len, changed.values()))
    report: dict = {"changed_lines": total, "executed": 0, "percent": None}
    if not total:
        return report
    hits: dict[str, set[int]] = {rel: set() for rel in changed}
    if run is not None:
        nonce = secrets.token_hex(8)
        seen = False

        def traced(cmd: list[str]) -> tuple[int, str]:
            nonlocal seen
            python, _dash_m, *rest = cmd
            code, out = run([python, "-c", _TRACER, nonce,
                             json.dumps(sorted(changed)), *traceable(rest)])
            for line in out.splitlines():
                if line.startswith(f"{_MARK} {nonce} "):
                    seen = True
                    for rel, lines in json.loads(line.split(" ", 2)[2]).items():
                        hits[rel].update(lines)
            return code, out

        failures = verify_mod.run_tests(root, traced) and not tolerate_failures
        if failures or not seen:
            report["error"] = ("could not measure: the suite passes normally but "
                               "not under tracing" if failures else
                               "could not measure: the test process ended early")
            return report
    missed = {rel: lines - hits[rel] for rel, lines in changed.items()}
    report["executed"] = total - sum(map(len, missed.values()))
    report["percent"] = round(100 * report["executed"] / total, 1)
    if any(missed.values()):
        report["missed"] = {rel: _ranges(m) for rel, m in missed.items() if m}
    return report
