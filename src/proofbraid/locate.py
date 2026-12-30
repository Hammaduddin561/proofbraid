"""Where is the fault? Compare what failing and passing tests execute.

A failed assertion often names only the test, never the function that went
wrong. Lines that failing tests run and passing tests mostly do not are the
better suspects (spectrum-based fault localization, Ochiai score). Before
Python 3.12 only whole functions are recorded, because tracing lines is slow
there. This only orders what the model is shown; it never decides acceptance.
"""

from __future__ import annotations

import json
import math
import secrets
from collections.abc import Callable
from pathlib import Path

from . import graph as graph_mod
from . import linecov
from . import verify as verify_mod

_MARK = "PROOFBRAID-SPECTRUM"

# Runs in the child as ``python -c``. argv: nonce, module name, arguments.
_RECORDER = '''
import json, os, runpy, sys, threading
nonce, module = sys.argv[1], sys.argv[2]
sys.argv = sys.argv[2:]
root = os.path.realpath(os.getcwd()) + os.sep
names, counts, totals = {}, {}, [0, 0]
current, state = set(), {"bad": False, "skip": False, "on": True}
def key(code):
    name = code.co_filename
    if name not in names:
        path = os.path.realpath(name)
        names[name] = (path[len(root):].replace(os.sep, "/")
                       if path.startswith(root) and name[:1] != "<" else None)
    return names[name]
def note(code, line=0):
    rel = key(code)
    if rel is not None and state["on"]:
        current.add((rel, code.co_firstlineno, code.co_name, line))
if hasattr(sys, "monitoring"):
    mon = sys.monitoring
    tool = next(i for i in (mon.PROFILER_ID, 3, 4) if mon.get_tool(i) is None)
    mon.use_tool_id(tool, "proofbraid")
    def on_line(code, line):
        note(code, line)
        return mon.DISABLE
    mon.register_callback(tool, mon.events.LINE, on_line)
    mon.set_events(tool, mon.events.LINE)
    restart = mon.restart_events
else:
    def profile(frame, event, arg):
        if event == "call":
            note(frame.f_code)
    threading.setprofile(profile)
    sys.setprofile(profile)
    restart = lambda: None
def begin():
    current.clear()
    state.update(bad=False, skip=False, on=True)
    restart()
def end():
    if state["skip"] and not state["bad"]:
        return
    side = 0 if state["bad"] else 1
    totals[side] += 1
    for item in current.copy():
        counts.setdefault(item, [0, 0])[side] += 1
if module == "pytest":
    import pytest
    class Plugin:
        def pytest_collectreport(self, report):
            if report.failed:
                state["bad"] = True
                end()
                state["bad"] = False
        def pytest_runtest_logstart(self, nodeid, location):
            begin()
        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            state["on"] = False  # printing a failure runs code of its own
            yield
            state["on"] = True
        def pytest_runtest_logreport(self, report):
            state["bad"] |= report.failed
            state["skip"] |= report.skipped
        def pytest_runtest_logfinish(self, nodeid, location):
            end()
def wrap(name, extra):
    import unittest
    original = getattr(unittest.TestResult, name)
    def method(self, *args):
        extra()
        return original(self, *args)
    setattr(unittest.TestResult, name, method)
try:
    if module == "pytest":
        sys.exit(pytest.main(sys.argv[1:], plugins=[Plugin()]))
    wrap("startTest", begin)
    wrap("stopTest", end)
    for name in ("addFailure", "addError"):
        wrap(name, lambda: state.update(bad=True))
    wrap("addSkip", lambda: state.update(skip=True))
    runpy.run_module(module, run_name="__main__", alter_sys=True)
finally:
    data = [[*item, *n] for item, n in counts.items() if n[0]]
    sys.__stdout__.write("\\n@MARK@ %s %s\\n" % (nonce, json.dumps([totals, data])))
    sys.__stdout__.flush()
'''.replace("@MARK@", _MARK)


def _symbol(graph: graph_mod.Graph, rel: str, first: int, name: str
            ) -> graph_mod.Symbol | None:
    """The indexed symbol of a code object, whose first line may be a decorator."""
    below = [sym for sym in graph.symbols
             if sym.file == rel and sym.name == name and sym.line >= first]
    if below:
        return min(below, key=lambda sym: sym.line)
    return graph_mod.symbol_covering(graph, rel, first)


def suspects(root: Path, graph: graph_mod.Graph,
             run: Callable[[list[str]], tuple[int, str]]) -> dict | None:
    """Run the suite in ``root`` (a copy) and rank the functions to look at.

    Returns ``{"failing", "passing", "output", "symbols"}``, or None when
    nothing fails or the run could not be recorded.
    """
    nonce = secrets.token_hex(8)
    totals = [0, 0]
    counts: dict[tuple[str, int, str, int], list[int]] = {}

    def recorded(cmd: list[str]) -> tuple[int, str]:
        code, out = run([cmd[0], "-c", _RECORDER, nonce, *linecov.traceable(cmd[2:])])
        kept = []
        for line in out.splitlines():
            if line.startswith(f"{_MARK} {nonce} "):
                part, data = json.loads(line.split(" ", 2)[2])
                for side in (0, 1):
                    totals[side] += part[side]
                for rel, first, name, line, bad, good in data:
                    entry = counts.setdefault((rel, first, name, line), [0, 0])
                    entry[0] += bad
                    entry[1] += good
            else:
                kept.append(line)
        return code, "\n".join(kept).strip()

    failures = verify_mod.run_tests(root, recorded)
    if not failures or not totals[0]:
        return None
    # A function counts as suspicious as its most suspicious line: one that every
    # test enters can still take the wrong branch only in the failing ones.
    scored: dict[tuple[str, int, str], tuple[float, float]] = {}
    for (rel, first, name, _line), (bad, good) in counts.items():
        score = bad / math.sqrt(totals[0] * (bad + good))
        best, total = scored.get((rel, first, name), (0.0, 0.0))
        scored[rel, first, name] = max(best, score), total + score
    found: dict[str, tuple[float, float, graph_mod.Symbol]] = {}
    for (rel, first, name), (best, total) in scored.items():
        sym = (None if graph_mod.is_test_rel(rel) or name == "<module>"
               else _symbol(graph, rel, first, name))
        if sym is None or sym.kind == "class":
            continue
        # A failing assertion prints its operands, which says nothing about them.
        weight = 0.5 if name == "__repr__" else 1.0
        key = f"{sym.file}:{sym.line}"
        found[key] = max(found.get(key, (0.0, 0.0, sym)),
                         (best * weight, total, sym), key=lambda item: item[:2])
    ranked = sorted(found.values(), key=lambda item: (
        -item[0], -item[1], item[2].file, item[2].line))
    return {"failing": totals[0], "passing": totals[1],
            "output": "\n".join(failures),
            "symbols": [sym for _best, _total, sym in ranked]}
