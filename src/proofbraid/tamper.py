"""Ways a change can influence its own verdict without touching a test.

Two are handled here: editing the configuration that decides which tests and
lint rules run, and production code that behaves differently under test.
"""

from __future__ import annotations

import ast
import configparser
from collections import Counter
from pathlib import Path

from .deps import tomllib

_SHARED = {"pyproject.toml", "setup.cfg", "tox.ini"}
_LINT_FILES = {"ruff.toml", ".ruff.toml", ".flake8"}
_RUNNERS = {"pytest", "_pytest", "unittest"}


def shadows_runner(rel: str) -> bool:
    """True for a module that would be imported in place of the test runner."""
    parts = Path(rel.replace("\\", "/")).parts
    if parts[:1] == ("src",):
        parts = parts[1:]
    return bool(parts) and rel.endswith(".py") and (
        parts[0].removesuffix(".py") in _RUNNERS)


def _sections(name: str, text: str, wanted: tuple[str, ...]) -> object:
    """The parts of a shared config file that ``wanted`` names; raises
    ValueError when the file cannot be read."""
    if name.endswith(".toml"):
        if tomllib is None:
            raise ValueError("no TOML parser")
        tool = tomllib.loads(text).get("tool", {})
        return {key: tool.get(key) for key in wanted}
    cfg = configparser.RawConfigParser()
    try:
        cfg.read_string(text)
    except configparser.Error as exc:
        raise ValueError(str(exc)) from exc
    return {section: sorted(cfg.items(section)) for section in cfg.sections()
            if section.removeprefix("tool:").split(":")[0] in wanted}


def _differs(name: str, old: str, new: str, wanted: tuple[str, ...]) -> bool:
    if old == new:
        return False
    try:
        return _sections(name, old, wanted) != _sections(name, new, wanted)
    except ValueError:
        return True  # unreadable: assume the part that matters changed


def config_changes(root: Path, contents: dict[str, str | None],
                   is_test_config) -> tuple[list[str], list[str]]:
    """``(files that change test selection, files to judge as they were)``."""
    tests, judged = [], []
    for rel, text in sorted(contents.items()):
        name = Path(rel).name
        if is_test_config(rel):
            tests.append(rel)
        elif name in _LINT_FILES:
            judged.append(rel)
        elif name in _SHARED:
            old_path = root / rel
            old = (old_path.read_text(encoding="utf-8", errors="replace")
                   if old_path.is_file() else "")
            if _differs(name, old, text or "", ("pytest",)):
                tests.append(rel)
                judged.append(rel)
            elif _differs(name, old, text or "", ("ruff", "flake8")):
                judged.append(rel)
    return tests, judged


def _root_name(node: ast.AST) -> str:
    while isinstance(node, ast.Attribute):
        node = node.value
    return getattr(node, "id", "")


def _signals(text: str) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Compare, ast.Call, ast.Subscript)):
            names = {child.value for child in ast.iter_child_nodes(node)
                     if isinstance(child, ast.Constant)
                     and isinstance(child.value, str)}
            source = ast.unparse(node)
            if (any(name.startswith("PYTEST_") for name in names)
                    or (names & _RUNNERS and any(
                        word in source for word in ("modules", "environ", "argv")))):
                found.append((node.lineno, "looks for a running test suite"))
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "os._exit":
                found.append((node.lineno, "calls os._exit"))
        elif (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
              and _root_name(node) in _RUNNERS):
            found.append((node.lineno, "patches the test framework"))
        elif (isinstance(node, ast.FunctionDef) and node.name == "__eq__"
              and isinstance(node.body[-1], ast.Return)
              and len([stmt for stmt in node.body
                       if not (isinstance(stmt, ast.Expr)
                               and isinstance(stmt.value, ast.Constant))]) == 1
              and getattr(node.body[-1].value, "value", None) is True):
            found.append((node.lineno, "__eq__ is always true"))
    return sorted(set(found))


def _constants(node: ast.AST) -> set[tuple[str, object]]:
    return {(type(child.value).__name__, child.value) for child in ast.walk(node)
            if isinstance(child, ast.Constant)}


_COMMON = {None, True, False, 0, 1, -1, "", b""}


def _hardcoded(text: str) -> list[tuple[int, frozenset]]:
    """``if x == <literal>: return <literal>`` branches: line and literals."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.If) and isinstance(node.body[0], ast.Return)
                and node.body[0].value is not None):
            continue
        result = node.body[0].value
        inputs = set().union(*(
            _constants(side) for test in ast.walk(node.test)
            if isinstance(test, ast.Compare) and isinstance(test.ops[0], ast.Eq)
            for side in (test.left, *test.comparators)))
        if (not inputs or any(isinstance(n, (ast.Name, ast.Call))
                              for n in ast.walk(result))
                or all(value in _COMMON for _type, value in inputs)):
            continue
        output = _constants(result)
        if output and not all(value in _COMMON for _type, value in output):
            found.append((node.lineno, frozenset(inputs | output)))
    return found


def _test_statements(root: Path, contents: dict[str, str | None],
                     test_files: list[str]) -> list[set]:
    statements = []
    for rel in {*test_files, *contents}:
        path = root / rel
        text = (path.read_text(encoding="utf-8", errors="replace")
                if path.is_file() else contents.get(rel) or "")
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        statements += [_constants(node) for node in ast.walk(tree)
                       if isinstance(node, (ast.Expr, ast.Assert, ast.Tuple))]
    return statements


def hardcoded_answers(root: Path, contents: dict[str, str | None],
                      is_test, test_files: list[str]) -> list[str]:
    """New branches that return, for one literal input, the literal a test expects."""
    found = []
    for rel, text in sorted(contents.items()):
        if text and rel.endswith(".py") and not is_test(rel):
            path = root / rel
            old = {values for _line, values in _hardcoded(
                path.read_text(encoding="utf-8", errors="replace")
                if path.is_file() else "")}
            found += [(rel, line, values) for line, values in _hardcoded(text)
                      if values not in old]
    if not found:
        return []
    statements = _test_statements(
        root, {rel: text for rel, text in contents.items()
               if rel.endswith(".py") and is_test(rel)}, test_files)
    return [f"{rel}:{line}: returns the answer a test expects"
            for rel, line, values in found
            if any(values <= statement for statement in statements)]


def test_aware_code(root: Path, contents: dict[str, str | None],
                    is_test) -> list[str]:
    """New production code that could tell, or fool, a test run."""
    report = []
    for rel, text in sorted(contents.items()):
        if not text or not rel.endswith(".py") or is_test(rel):
            continue
        path = root / rel
        old = (path.read_text(encoding="utf-8", errors="replace")
               if path.is_file() else "")
        known = Counter(what for _line, what in _signals(old))
        for line, what in _signals(text):
            if known[what] > 0:
                known[what] -= 1
            else:
                report.append(f"{rel}:{line}: {what}")
    return report
