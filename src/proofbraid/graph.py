"""AST dependency graph indexer.

Today this covers Python via the stdlib ``ast`` module: for every ``.py``
file it records top-level functions, classes and methods, module imports,
and a call graph (which local symbol calls which). That is the structure
vector retrieval cannot see: who imports whom, and which interfaces a
change would actually break.

SEAM FOR OTHER LANGUAGES: ``index_file`` is the only Python-specific
function. A tree-sitter backend would replace it with a per-language
parser producing the same ``Symbol``/edge shape; everything downstream
(retrieval, prompting, verification) is language-agnostic.
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import json
import operator
import os
import re
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import deps

IGNORE_DIRS = {
    ".git", ".proofbraid", "__pycache__", ".venv", "venv", "node_modules",
    ".tox", ".mypy_cache", ".pytest_cache", "dist", "build", ".eggs",
}


@dataclass
class Symbol:
    """A named code unit: function, class, or method."""
    name: str
    kind: str  # "function" | "class" | "method"
    file: str
    line: int
    calls: list[str] = field(default_factory=list)
    end_line: int = 0  # last line of the body; 0 = unknown (old indexes)


@dataclass
class Graph:
    root: str
    files: dict[str, str] = field(default_factory=dict)  # rel path -> sha256
    symbols: list[Symbol] = field(default_factory=list)
    imports: dict[str, list[str]] = field(default_factory=dict)  # file -> modules
    git_head: str | None = None  # HEAD commit at index time, if a git repo
    git_revs: dict[str, str] = field(default_factory=dict)  # rel -> last commit

    def to_json(self) -> str:
        data = asdict(self)
        return json.dumps(data, indent=2)

    @classmethod
    def from_json(cls, text: str) -> "Graph":
        data = json.loads(text)
        data["symbols"] = [Symbol(**s) for s in data["symbols"]]
        return cls(**data)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_revs(root: Path, files: list[str]) -> tuple[str | None, dict[str, str]]:
    """Provenance: HEAD commit + last commit touching each file.

    Returns (None, {}) when root is not a git repo or git is unavailable.
    Never raises: provenance is metadata, not a reason to fail indexing.
    """
    import subprocess

    if not (root / ".git").exists():
        return None, {}
    try:
        head_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True,
            text=True, timeout=10)
        head = head_proc.stdout.strip() if head_proc.returncode == 0 else None
        # One walk over history, newest first, not one process per file.
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=off", "log", "--relative",
             "--format=%x00%H", "--name-only"],
            cwd=root, capture_output=True, text=True, timeout=30)
        revs: dict[str, str] = {}
        wanted = set(files)
        for entry in proc.stdout.split("\0")[1:]:
            commit, _, names = entry.partition("\n")
            for rel in wanted.intersection(names.splitlines()):
                revs[rel] = commit
                wanted.discard(rel)
            if not wanted:
                break
        return head, revs
    except (OSError, subprocess.SubprocessError):
        return None, {}


def _index_python_file(path: Path, rel: str) -> tuple[list[Symbol], list[str]]:
    """Parse one Python file. Unparseable files yield no symbols, never crash."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, ValueError):
        return [], []
    symbols: list[Symbol] = []
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                imports.append(alias.name)
            if isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(_symbol_from_func(node, rel, "function"))
        elif isinstance(node, ast.ClassDef):
            symbols.append(Symbol(node.name, "class", rel, node.lineno,
                                  end_line=node.end_lineno or node.lineno))
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(_symbol_from_func(item, rel, "method"))
    return symbols, sorted(set(imports))


def _symbol_from_func(node: ast.FunctionDef | ast.AsyncFunctionDef,
                      rel: str, kind: str) -> Symbol:
    calls = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Name):
                calls.add(func.id)
            elif isinstance(func, ast.Attribute):
                calls.add(func.attr)
    return Symbol(node.name, kind, rel, node.lineno, sorted(calls),
                  end_line=node.end_lineno or node.lineno)


def iter_python_files(root: Path):
    """Yield ``.py`` files under root.

    Ignored directories are not descended. Symlinks are not followed, and
    symlinked files are skipped, so a link cannot pull the rest of the
    filesystem into the graph.
    """
    root = root.resolve()
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        kept = []
        for name in dirnames:
            path = Path(dirpath) / name
            if name in IGNORE_DIRS or path.is_symlink():
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            if not name.endswith(".py"):
                continue
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            yield path


def index_repo(root: Path) -> Graph:
    """Index every .py file under root, skipping VCS/venv/cache dirs and symlinks."""
    root = root.resolve()
    graph = Graph(root=str(root))
    files = sorted(iter_python_files(root), key=lambda path: path.relative_to(root).as_posix())
    for path in files:
        rel = path.relative_to(root).as_posix()
        graph.files[rel] = _sha256(path)
        symbols, imports = _index_python_file(path, rel)
        graph.symbols.extend(symbols)
        graph.imports[rel] = imports
    head, revs = _git_revs(root, sorted(graph.files))
    graph.git_head = head
    graph.git_revs = revs
    return graph


def graph_path(root: Path) -> Path:
    return root.resolve() / ".proofbraid" / "graph.json"


def save_graph(graph: Graph) -> Path:
    path = graph_path(Path(graph.root))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(graph.to_json(), encoding="utf-8")
    return path


def load_graph(root: Path) -> Graph | None:
    path = graph_path(root)
    if not path.exists():
        return None
    return Graph.from_json(path.read_text(encoding="utf-8"))


def lexical_ranked(graph: Graph, task: str) -> list[Symbol]:
    """Symbols ordered by lexical match against the task words.

    Shared by plain lexical retrieval and hybrid retrieval so both rank
    the lexical signal identically.
    """
    words = {w.strip("()[]{}:,.`'\"").lower() for w in task.split()}
    words = {w for w in words if len(w) > 2}
    scored: list[tuple[int, Symbol]] = []
    for sym in graph.symbols:
        score = 0
        name = sym.name.lower()
        for w in words:
            if w in name or name in w:
                score += 3
            if any(w in c.lower() for c in sym.calls):
                score += 1
        if score:
            scored.append((score, sym))
    scored.sort(key=lambda item: -item[0])
    return [sym for _, sym in scored]


def _symbol_key(sym: Symbol) -> str:
    return f"{sym.file}::{sym.kind}::{sym.name}::{sym.line}"


def _task_words(task: str) -> set[str]:
    words = {w.strip("()[]{}:,.`'\"").lower() for w in task.split()}
    return {w for w in words if len(w) > 2}


_IDENTIFIER = re.compile(r"(?<![\w.])[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?:\(|\b)")


def named_symbols(graph: Graph, task: str) -> list[Symbol]:
    """Symbols the task points at: by name, or by a traceback location.

    A plain word such as "add" or "return" is not a reference. It has to look
    like code: ``snake_case``, ``CamelCase``, ``Dotted.name`` or ``call()``.
    """
    names: dict[str, str] = {}  # name -> the class or module it was written with
    for found in _IDENTIFIER.findall(task):
        called = found.endswith("(")
        *owners, name = found.rstrip("(").split(".")
        if called or owners or "_" in name.strip("_") or re.search(r"[a-z][A-Z]", name):
            names.setdefault(name, owners[-1] if owners else "")
            for owner in owners:
                names.setdefault(owner, "")
    classes: dict[str, set[str]] = {}
    for sym in graph.symbols:
        if sym.kind == "class":
            classes.setdefault(sym.name, set()).add(sym.file)
    matched = []
    for sym in graph.symbols:
        if sym.name not in names:
            continue
        homes = classes.get(names[sym.name])
        if homes and sym.file not in homes:
            continue  # ``A.run`` does not mean the ``run`` of another file
        matched.append(sym)
    # A name found in many places says little; a method says more than its
    # class, and production code more than a test.
    seen = Counter(sym.name for sym in matched)
    matched.sort(key=lambda sym: (
        is_test_rel(sym.file), seen[sym.name] > 3, sym.kind == "class"))
    # In a traceback the innermost frame, printed last, is nearest the fault.
    files = {sym.file for sym in graph.symbols}
    located = [sym for rel, line in reversed(_locations_in_order(task))
               for match in _match_files(files, rel)
               if (sym := symbol_covering(graph, match, line))]
    picked: dict[str, Symbol] = {}
    for sym in [*(s for s in located if not is_test_rel(s.file)), *matched, *located]:
        picked.setdefault(_symbol_key(sym), sym)
    return list(picked.values())


def _locations_in_order(text: str) -> list[tuple[str, int]]:
    hits = [(m.start(), m[1].replace("\\", "/"), int(m[2]))
            for pattern in (_FILE_LINE, _PY_LINE) for m in pattern.finditer(text)]
    return [(rel, line) for _start, rel, line in sorted(hits)]


def reverse_dependents(graph: Graph, seeds: list[Symbol],
                       limit: int = 12) -> list[Symbol]:
    """Rank symbols that depend on ``seeds`` (callers), DADG-style.

    Weighted by call multiplicity toward a seed and a same-file boost.
    Returns dependents only (not the seeds themselves), highest weight first.
    """
    if not seeds:
        return []
    seed_keys = {_symbol_key(s) for s in seeds}
    seed_names = {s.name for s in seeds}
    seed_files = {s.file for s in seeds}
    scored: list[tuple[float, str, Symbol]] = []
    for sym in graph.symbols:
        key = _symbol_key(sym)
        if key in seed_keys:
            continue
        weight = 0.0
        for call in sym.calls:
            if call in seed_names:
                weight += 1.0
        if weight <= 0:
            continue
        if sym.file in seed_files:
            weight *= 1.5
        scored.append((-weight, key, sym))
    scored.sort()
    return [sym for _, _, sym in scored[:limit]]


def expand_neighbors(graph: Graph, seeds: list[Symbol],
                     limit: int = 12) -> list[Symbol]:
    """Keep seeds, then append reverse dependents, callees, and callers."""
    picked = list(seeds)
    seen = {_symbol_key(s) for s in picked}
    seed_names = {s.name for s in seeds}
    # Prefer reverse dependents of seeds (impact surface) before callees.
    for sym in reverse_dependents(graph, seeds, limit=limit):
        key = _symbol_key(sym)
        if key in seen:
            continue
        picked.append(sym)
        seen.add(key)
        if len(picked) >= limit:
            return picked[:limit]
    # Callees named by a seed.
    for sym in graph.symbols:
        if _symbol_key(sym) in seen:
            continue
        if any(sym.name in p.calls for p in seeds):
            picked.append(sym)
            seen.add(_symbol_key(sym))
            if len(picked) >= limit:
                return picked[:limit]
    # Remaining callers that name a seed (covers name collisions reverse
    # dependents may have already filled).
    for sym in graph.symbols:
        if _symbol_key(sym) in seen:
            continue
        if any(name in sym.calls for name in seed_names):
            picked.append(sym)
            seen.add(_symbol_key(sym))
            if len(picked) >= limit:
                return picked[:limit]
    return picked[:limit]


def importance_rank(graph: Graph, symbols: list[Symbol], task: str,
                    iterations: int = 20, damping: float = 0.85) -> list[Symbol]:
    """Reorder symbols by personalized importance on the call graph.

    Aider-style: restart mass on task-mentioned names, edges from caller to
    callee. Pure stdlib power iteration — no NetworkX.
    """
    if len(symbols) <= 1:
        return list(symbols)
    keys = [_symbol_key(s) for s in symbols]
    index = {key: i for i, key in enumerate(keys)}
    by_name: dict[str, list[int]] = {}
    for i, sym in enumerate(symbols):
        by_name.setdefault(sym.name, []).append(i)
    n = len(symbols)
    # Out-edges: caller -> callee indices that are also in the candidate set.
    outs: list[list[int]] = [[] for _ in range(n)]
    for i, sym in enumerate(symbols):
        for callee in sym.calls:
            for j in by_name.get(callee, []):
                if j != i:
                    outs[i].append(j)
    words = _task_words(task)
    personal = [0.0] * n
    for i, sym in enumerate(symbols):
        name = sym.name.lower()
        score = 0.0
        for w in words:
            if w in name or name in w:
                score += 1.0
        personal[i] = score
    total = sum(personal)
    if total <= 0:
        personal = [1.0 / n] * n
    else:
        personal = [p / total for p in personal]
    rank = list(personal)
    for _ in range(iterations):
        nxt = [(1.0 - damping) * p for p in personal]
        for i, targets in enumerate(outs):
            if not targets:
                # Dangling mass redistributes via personalization.
                for j, p in enumerate(personal):
                    nxt[j] += damping * rank[i] * p
                continue
            share = damping * rank[i] / len(targets)
            for j in targets:
                nxt[j] += share
        rank = nxt
    ordered = sorted(range(n), key=lambda i: (-rank[i], keys[i]))
    return [symbols[i] for i in ordered]


def retrieve_spans(graph: Graph, task: str, limit: int = 8) -> list[Symbol]:
    """Retrieve symbols structurally related to the task.

    Lexical match on the task words against symbol names, then direct
    callers/callees, then importance ranking under the budget. This is
    deliberately structural: a symbol mentioned in the task plus its
    neighbors, not a similarity ranking over the whole repo.
    """
    seeds = lexical_ranked(graph, task)[:limit]
    picked = expand_neighbors(graph, seeds, limit=limit + 4)
    return importance_rank(graph, picked, task)


def explain_retrieval(graph: Graph, task: str, spans: list[Symbol], *,
                      mode: str, seed_limit: int = 8) -> dict:
    """Compact retrieval report for measurement (lexical vs hybrid, neighbors).

    Mode is who produced the seeds (``lexical`` or ``hybrid``). Neighbors are
    symbols that were not in the lexical/hybrid seed cut but were pulled in
    by the call graph.
    """
    lex = lexical_ranked(graph, task)
    seed_keys = {_symbol_key(s) for s in lex[:seed_limit]}
    seeds = []
    neighbors = []
    for sym in spans:
        entry = {
            "name": sym.name,
            "kind": sym.kind,
            "file": sym.file,
            "line": sym.line,
            "calls": list(sym.calls),
        }
        if _symbol_key(sym) in seed_keys or any(
                sym.name == s.name and sym.file == s.file for s in lex[:seed_limit]):
            seeds.append(entry)
        else:
            neighbors.append(entry)
    # If hybrid reordered seeds, still label the first seed_limit as seeds
    # when the lexical set is empty (fallback to first N spans).
    if not seeds and spans:
        seeds = [{
            "name": s.name, "kind": s.kind, "file": s.file,
            "line": s.line, "calls": list(s.calls),
        } for s in spans[:seed_limit]]
        neighbors = [{
            "name": s.name, "kind": s.kind, "file": s.file,
            "line": s.line, "calls": list(s.calls),
        } for s in spans[seed_limit:]]
    return {
        "mode": mode,
        "task": task,
        "seed_count": len(seeds),
        "neighbor_count": len(neighbors),
        "total": len(spans),
        "seeds": seeds,
        "neighbors": neighbors,
    }


SIGNATURE_CHAR_CAP = 160


def signature_line(root: Path, sym: Symbol) -> str:
    """First source line of a symbol, for the compact prompt map."""
    path = Path(root) / sym.file
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return f"{sym.kind} {sym.name}"
    if 1 <= sym.line <= len(lines):
        text = lines[sym.line - 1].strip() or f"{sym.kind} {sym.name}"
    else:
        text = f"{sym.kind} {sym.name}"
    if len(text) <= SIGNATURE_CHAR_CAP:
        return text
    return text[:SIGNATURE_CHAR_CAP] + "..."


def stale_files(graph: Graph, root: Path) -> list[str]:
    """Indexed files whose bytes changed, plus Python files not in the graph.

    A new ``.py`` file is stale context too: the graph does not mention it
    yet, so retrieval cannot see it. Ignored directories and symlinks are
    not treated as new source files.
    """
    root = root.resolve()
    current = {
        path.relative_to(root).as_posix(): path for path in iter_python_files(root)
    }
    stale = []
    for rel, old_hash in graph.files.items():
        path = current.get(rel)
        if path is None or _sha256(path) != old_hash:
            stale.append(rel)
    for rel in sorted(current):
        if rel not in graph.files:
            stale.append(rel)
    return stale


def reindex_dirty(graph: Graph, root: Path,
                  dirty: list[str] | None = None) -> tuple[Graph, list[str]]:
    """Surgically reparse dirty files instead of a full-repo rebuild.

    Keeps symbols/imports for unchanged paths. For each dirty path: drop old
    symbols and imports, re-index if the file still exists, or remove the
    entry if it was deleted. Returns ``(graph, changed_rels)``.
    """
    root = root.resolve()
    changed = list(dirty) if dirty is not None else stale_files(graph, root)
    if not changed:
        return graph, []
    drop = set(changed)
    graph.symbols = [s for s in graph.symbols if s.file not in drop]
    for rel in drop:
        graph.files.pop(rel, None)
        graph.imports.pop(rel, None)
        graph.git_revs.pop(rel, None)
    for rel in sorted(drop):
        path = root / rel
        if not path.is_file() or path.is_symlink() or not rel.endswith(".py"):
            continue
        if any(part in IGNORE_DIRS for part in Path(rel).parts):
            continue
        graph.files[rel] = _sha256(path)
        symbols, imports = _index_python_file(path, rel)
        graph.symbols.extend(symbols)
        graph.imports[rel] = imports
    head, revs = _git_revs(root, sorted(graph.files))
    graph.git_head = head
    # Merge fresh revs for dirty paths; keep others when git still reports them.
    if revs:
        graph.git_revs.update(revs)
    graph.root = str(root)
    return graph, sorted(drop)


def file_rank(graph: Graph, task: str, limit: int = 8) -> list[str]:
    """Rank files for the Agentless-style file → skeleton → span cascade.

    Combines lexical symbol hits with path-token matches from the task.
    Content-conditioned (PathSwap): path tokens alone never dominate.
    """
    words = _task_words(task)
    scores: dict[str, float] = {}
    for sym in lexical_ranked(graph, task):
        scores[sym.file] = scores.get(sym.file, 0.0) + 3.0
    for rel in graph.files:
        path_l = rel.lower()
        for w in words:
            if w in path_l:
                scores[rel] = scores.get(rel, 0.0) + 1.0
    ranked = sorted(scores, key=lambda rel: (-scores[rel], rel))
    if not ranked:
        # Fall back to files that hold the most symbols.
        counts: dict[str, int] = {}
        for sym in graph.symbols:
            counts[sym.file] = counts.get(sym.file, 0) + 1
        ranked = sorted(counts, key=lambda rel: (-counts[rel], rel))
    return ranked[:limit]


def skeleton_for_file(root: Path, graph: Graph, rel: str) -> list[str]:
    """AST skeleton lines (headers only) for one file — Agentless stage 2."""
    lines = []
    for sym in sorted(
            (s for s in graph.symbols if s.file == rel),
            key=lambda s: (s.line, s.name)):
        lines.append(f"{sym.line}: {signature_line(root, sym)}")
    return lines


def span_window(root: Path, sym: Symbol, radius: int = 10
                ) -> tuple[int, int, str]:
    """Return ``(start_line, end_line, text)`` for ``sym`` expanded by ±radius.

    Line numbers are 1-based inclusive. Used for Agentless-style edit windows.
    """
    path = Path(root) / sym.file
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return sym.line, sym.line, ""
    start = max(1, sym.line - radius)
    end = min(len(lines), max(sym.end_line or sym.line, sym.line) + radius)
    text = "\n".join(lines[start - 1:end])
    return start, end, text


def diagnose_locations(error: str) -> list[tuple[str, int]]:
    """Parse ``path:line`` / traceback locations from verifier or lint output."""
    hits: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for pattern in (_FILE_LINE, _PY_LINE):
        for match in pattern.finditer(error):
            rel = match.group(1).replace("\\", "/")
            line = int(match.group(2))
            key = (rel, line)
            if key in seen:
                continue
            seen.add(key)
            hits.append(key)
    return hits


def symbol_scoped_diagnostics(graph: Graph, root: Path, error: str,
                              limit: int = 4) -> str:
    """Aider-shaped SA feedback: enclose each diagnostic in its AST symbol.

    Attaches a short snippet around the failing line so retries see structure,
    not bare line numbers.
    """
    locations = diagnose_locations(error)
    if not locations:
        return ""
    files = {sym.file for sym in graph.symbols}
    parts = ["SYMBOL-SCOPED DIAGNOSTICS:"]
    used = 0
    for mentioned, line in locations:
        matches = _match_files(files, mentioned)
        if not matches:
            # Still try relative path as-is for lint on changed files.
            matches = [mentioned] if mentioned.endswith(".py") else []
        for rel in matches[:1]:
            sym = symbol_covering(graph, rel, line)
            if sym is None:
                parts.append(f"- {rel}:{line} (no enclosing symbol)")
                used += 1
            else:
                start, end, text = span_window(root, sym, radius=3)
                snippet = text if len(text) <= 600 else text[:600] + "\n..."
                parts.append(
                    f"- {sym.kind} {sym.name} in {rel}:{line} "
                    f"(window {start}-{end}):\n{snippet}"
                )
                used += 1
            if used >= limit:
                return "\n".join(parts)
    return "\n".join(parts) if used else ""


_FILE_LINE = re.compile(r"""File ["']([^"']+\.py)["'], line (\d+)""")
_PY_LINE = re.compile(r"""((?:[\w.-]+/)*[\w.-]+\.py):(\d+)""")
_BUILTINS = set(dir(builtins))
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


_HOOK_NAMES = {"conftest.py", "sitecustomize.py", "usercustomize.py"}


def is_hook_rel(rel: str) -> bool:
    """True for pytest/import hooks that can rewrite test outcomes."""
    path = Path(rel.replace("\\", "/"))
    name = path.name.lower()
    if name in _HOOK_NAMES:
        return True
    return name.endswith(".pth")


def is_test_config_rel(rel: str) -> bool:
    """True for files that hold nothing but pytest configuration."""
    return Path(rel.replace("\\", "/")).name in {
        "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}


def is_test_rel(rel: str) -> bool:
    """True for files that can change what the test suite accepts.

    Pytest and unittest collect ``test_*.py`` and ``*_test.py``. A
    ``tests`` or ``test`` directory is the suite too. Oracle hooks
    (``conftest.py``, ``sitecustomize.py``, ``*.pth``, …) change
    fixtures or import machinery without being collected as tests.
    """
    path = Path(rel.replace("\\", "/"))
    name = path.name.lower()
    if is_hook_rel(rel) or is_test_config_rel(rel):
        return True
    if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
        return True
    if name.endswith(".py") and name.startswith("pytest_"):
        return True
    return any(part in {"tests", "test"} for part in path.parts[:-1])


def oracle_rels(root: Path) -> list[str]:
    """Every relative path in ``root`` that can rewrite the acceptance suite."""
    root = root.resolve()
    found: list[str] = []
    for path in iter_python_files(root):
        rel = path.relative_to(root).as_posix()
        if is_test_rel(rel):
            found.append(rel)
    # ``*.pth`` files are not collected by iter_python_files.
    for path in root.rglob("*.pth"):
        if not path.is_file() or path.is_symlink():
            continue
        if any(part in IGNORE_DIRS for part in path.relative_to(root).parts):
            continue
        found.append(path.relative_to(root).as_posix())
    return sorted(set(found))


def _parse(text: str) -> ast.AST | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


def _binding_names(tree: ast.AST) -> set[str]:
    """Names a file defines: functions, classes, imports, assignments, args."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
            arg_node = node.args
            for arg in list(arg_node.posonlyargs) + list(arg_node.args) + list(arg_node.kwonlyargs):
                names.add(arg.arg)
            if arg_node.vararg:
                names.add(arg_node.vararg.arg)
            if arg_node.kwarg:
                names.add(arg_node.kwarg.arg)
        elif isinstance(node, ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Lambda):
            arg_node = node.args
            for arg in list(arg_node.posonlyargs) + list(arg_node.args) + list(arg_node.kwonlyargs):
                names.add(arg.arg)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name
                names.add(bound.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            # Assignments, loop and comprehension targets, ``with ... as``.
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
    return names


def _method_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.add(item.name)
    return names


def _call_keys(tree: ast.AST) -> set[tuple[str, str]]:
    """Bare calls and ``self``/``cls`` method calls.

    ``value.append()`` is not included. That pattern is a method on a
    value the tests can execute; it is not an invented local function.
    """
    found: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            found.add(("name", func.id))
        elif (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
              and func.value.id in {"self", "cls"}):
            found.add(("method", func.attr))
    return found


def _call_sites(tree: ast.AST) -> list[tuple[str, str, int]]:
    sites = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            sites.append(("name", func.id, node.lineno))
        elif (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
              and func.value.id in {"self", "cls"}):
            sites.append(("method", func.attr, node.lineno))
    return sites


def _import_keys(tree: ast.AST) -> set[tuple]:
    keys: set[tuple] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                keys.add(("import", alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                keys.add(("from", node.level, module, alias.name, node.lineno))
    return keys


def _optional_import_lines(tree: ast.AST) -> set[int]:
    """Lines of imports whose failure the code handles itself."""
    def catches(handler: ast.ExceptHandler) -> bool:
        kinds = (handler.type.elts if isinstance(handler.type, ast.Tuple)
                 else [handler.type])
        return any(isinstance(kind, ast.Name)
                   and kind.id in {"ImportError", "ModuleNotFoundError"}
                   for kind in kinds)

    return _import_lines(
        stmt for attempt in ast.walk(tree) if isinstance(attempt, ast.Try)
        and any(map(catches, attempt.handlers)) for stmt in attempt.body)


def _import_lines(stmts) -> set[int]:
    return {node.lineno for stmt in stmts for node in ast.walk(stmt)
            if isinstance(node, (ast.Import, ast.ImportFrom))}


def _other_python_lines(tree: ast.AST) -> set[int]:
    """Lines of imports behind a ``sys.version_info`` test that is not this
    interpreter's branch, so nothing here can resolve them."""
    compare = {ast.GtE: operator.ge, ast.Gt: operator.gt,
               ast.Lt: operator.lt, ast.LtE: operator.le}
    found: set[int] = set()
    for node in ast.walk(tree):
        test = getattr(node, "test", None)
        if not (isinstance(node, ast.If) and isinstance(test, ast.Compare)
                and ast.unparse(test.left) == "sys.version_info"
                and len(test.ops) == 1 and type(test.ops[0]) in compare):
            continue
        try:
            version = ast.literal_eval(test.comparators[0])
            taken = compare[type(test.ops[0])](sys.version_info, version)
        except (ValueError, TypeError):
            continue
        found |= _import_lines(node.orelse if taken else node.body)
    return found


class _ClassScope:
    """Decides whether ``self.name`` could exist on a class.

    Only a class whose whole ancestry is in the repo can be ruled out. A base
    from elsewhere (``dict``, a framework class) may define anything.
    """

    def __init__(self, root: Path, graph: Graph, sources: dict[str, str]):
        self.root, self.graph, self.sources = root, graph, sources
        self.trees: dict[str, ast.AST | None] = {}

    def _find(self, name: str, tree: ast.AST) -> list[ast.ClassDef]:
        trees = [tree]
        files = {s.file for s in self.graph.symbols
                 if s.kind == "class" and s.name == name} | {
                     rel for rel, text in self.sources.items()
                     if rel.endswith(".py") and f"class {name}" in text}
        for rel in files:
            if rel not in self.trees:
                text = self.sources.get(rel)
                if text is None:
                    text = (self.root / rel).read_text(
                        encoding="utf-8", errors="replace")
                self.trees[rel] = _parse(text)
            if self.trees[rel] is not None:
                trees.append(self.trees[rel])
        return [node for item in trees for node in ast.walk(item)
                if isinstance(node, ast.ClassDef) and node.name == name]

    def may_have(self, name: str, tree: ast.AST, line: int) -> bool:
        enclosing = [node for node in ast.walk(tree)
                     if isinstance(node, ast.ClassDef)
                     and node.lineno <= line <= (node.end_lineno or line)]
        if not enclosing:
            return True  # ``self`` outside a class: a mixin-style function
        queue = [max(enclosing, key=lambda node: node.lineno)]
        seen: set[int] = set()
        while queue:
            cls = queue.pop()
            if id(cls) in seen:
                continue
            seen.add(id(cls))
            if cls.keywords or cls.decorator_list:
                return True  # a metaclass or decorator can add attributes
            for node in ast.walk(cls):
                if (isinstance(node, _DEFS)
                        and node.name in {name, "__getattr__", "__getattribute__"}):
                    return True
                if (isinstance(node, (ast.Name, ast.Attribute))
                        and isinstance(node.ctx, ast.Store)
                        and getattr(node, "attr", getattr(node, "id", "")) == name):
                    return True
            for base in cls.bases:
                if isinstance(base, ast.Subscript):
                    base = base.value  # Generic[T]
                label = getattr(base, "attr", getattr(base, "id", ""))
                if label == "object":
                    continue
                local = self._find(label, tree)
                if not local:
                    return True
                queue.extend(local)
        return False


def _module_file(module: str, files: set[str]) -> str | None:
    if not module:
        return None
    parts = module.split(".")
    py = "/".join(parts) + ".py"
    init = "/".join(parts) + "/__init__.py"
    if py in files:
        return py
    if init in files:
        return init
    return None


def _relative_module(rel: str, level: int, module: str) -> str:
    parts = list(Path(rel).parent.parts)
    extra = max(level - 1, 0)
    if extra:
        parts = parts[:-extra] if extra <= len(parts) else []
    if module:
        parts.extend(module.split("."))
    return ".".join(part for part in parts if part and part != ".")


def _is_stdlib(module: str) -> bool:
    top = module.split(".")[0] if module else ""
    return bool(top) and top in sys.stdlib_module_names


def _exports(rel: str, root: Path, graph: Graph,
             sources: dict[str, str]) -> set[str]:
    """Names a module defines after the proposal, or before it if untouched.

    The graph only records functions, classes and methods, so an untouched
    module is parsed from disk to see its constants and re-exports too.
    """
    text = sources.get(rel)
    if text is None:
        src = root / rel
        if src.is_file() and not src.is_symlink():
            text = src.read_text(encoding="utf-8", errors="replace")
    if text is not None:
        tree = _parse(text)
        return _binding_names(tree) if tree is not None else set()
    return {sym.name for sym in graph.symbols if sym.file == rel}


def _known_external(graph: Graph, files: set[str]) -> set[str]:
    """Top-level modules the repo already imports that are not local files."""
    symbol_names = {sym.name for sym in graph.symbols}
    known: set[str] = set()
    for names in graph.imports.values():
        for name in names:
            top = name.split(".")[0]
            if top in symbol_names:
                continue
            if _module_file(top, files) or _module_file(name, files):
                continue
            known.add(top)
    return known


def unresolved_references(root: Path, graph: Graph,
                          sources: dict[str, str]) -> list[str]:
    """New calls and imports in ``sources`` that nothing in the repo defines.

    Checked after the proposal is written to the temp copy. A new bare call
    must be a builtin, a symbol already in the graph, or a name the proposal
    itself defines. A new import must be the standard library, a module this
    repo already imports, a declared dependency (see ``deps``), or a file in
    the repo, and a name taken from a
    local module must be defined there. Test files are skipped: ``assertEqual``
    is the framework, and the test oracle covers them separately.
    """
    files = set(graph.files) | {rel for rel in sources if rel.endswith(".py")}
    definitions: set[str] = set()
    methods = {sym.name for sym in graph.symbols if sym.kind == "method"}
    for rel, text in sources.items():
        if not rel.endswith(".py") or is_test_rel(rel):
            continue
        tree = _parse(text)
        if tree is None:
            continue
        definitions |= _binding_names(tree)
        methods |= _method_names(tree)
    graph_names = {sym.name for sym in graph.symbols}
    known = _known_external(graph, files)
    scope = _ClassScope(root, graph, sources)
    declared: tuple[set[str], set[str]] | None = None
    local_tops = {part for rel in files for part in Path(rel).with_suffix("").parts}

    def dependency_problem(module: str, optional: bool) -> str | None:
        """None when ``module`` is a usable declared dependency."""
        nonlocal declared
        if declared is None:
            declared = deps.declared(root, sources)
        problem = deps.import_problem(module, *declared, optional=optional)
        if problem and module.split(".")[0] in local_tops:
            return "not found in the repo"
        return problem

    problems: list[str] = []
    seen: set[str] = set()

    def add(message: str) -> None:
        if message not in seen:
            seen.add(message)
            problems.append(message)

    for rel, text in sorted(sources.items()):
        if not rel.endswith(".py") or is_test_rel(rel):
            continue
        new_tree = _parse(text)
        if new_tree is None:
            continue
        original = ""
        src = root / rel
        if src.is_file() and not src.is_symlink():
            original = src.read_text(encoding="utf-8", errors="replace")
        old_tree = _parse(original) if original else None
        old_calls = _call_keys(old_tree) if old_tree is not None else set()
        for kind, name, line in _call_sites(new_tree):
            if (kind, name) in old_calls:
                continue
            if kind == "name":
                if name in _BUILTINS or name in graph_names or name in definitions:
                    continue
                add(f"unresolved call {name} in {rel}:{line}")
            else:
                if name.startswith("__") and name.endswith("__"):
                    continue
                if (name in methods or name in definitions
                        or scope.may_have(name, new_tree, line)):
                    continue
                add(f"unresolved method {name} in {rel}:{line}")
        optional = _optional_import_lines(new_tree)
        old_imports = set()
        if old_tree is not None:
            old_imports = {key[:-1] for key in _import_keys(old_tree)}
        unreachable = _other_python_lines(new_tree)
        blamed: set[str] = set()
        for key in _import_keys(new_tree):
            if key[:-1] in old_imports or key[-1] in unreachable:
                continue
            if key[0] == "import":
                module, line = key[1], key[2]
                if (_is_stdlib(module) or module.split(".")[0] in known
                        or _module_file(module, files)):
                    continue
                problem = dependency_problem(module, line in optional)
                if problem:
                    add(f"unresolved import {module} in {rel}:{line} ({problem})")
            else:
                _kind, level, module, name, line = key
                resolved = _relative_module(rel, level, module) if level else module
                label = resolved or "."
                if name != "*" and (_is_stdlib(resolved) or (
                        resolved.split(".")[0] in known if resolved else False)):
                    continue
                target = _module_file(resolved, files) if resolved else None
                if name == "*":
                    if (target is None and not _is_stdlib(resolved)
                            and resolved.split(".")[0] not in known
                            and (level or dependency_problem(
                                resolved, line in optional))):
                        add(f"unresolved import * from {label} in {rel}:{line}")
                    continue
                if target is not None and name in _exports(target, root, graph, sources):
                    continue
                child = f"{resolved}.{name}" if resolved else name
                if _module_file(child, files):
                    continue
                if target is None and (_is_stdlib(resolved) or (
                        resolved.split(".")[0] in known if resolved else False)):
                    continue
                shown = f"{name} from {label}" if label else name
                if not target and not level:
                    if resolved in blamed:
                        continue  # one report per missing package and file
                    blamed.add(resolved)
                problem = (f"{target} does not define it" if target else
                           "not found in the repo" if level else
                           dependency_problem(resolved, line in optional))
                if problem:
                    add(f"unresolved import {shown} in {rel}:{line} ({problem})")
    return problems


def _match_files(files: set[str], mentioned: str) -> list[str]:
    mentioned = mentioned.replace("\\", "/").lstrip("./")
    exact = [rel for rel in files if rel == mentioned or rel.endswith("/" + mentioned)]
    if exact:
        return exact
    base = mentioned.split("/")[-1]
    return [rel for rel in files if rel.split("/")[-1] == base]


def symbol_covering(graph: Graph, rel: str, line: int) -> Symbol | None:
    """The tightest symbol whose body contains ``line``."""
    hits = []
    for sym in graph.symbols:
        if sym.file != rel:
            continue
        end = sym.end_line or sym.line
        if sym.line <= line <= end:
            hits.append(sym)
    if not hits:
        return None
    hits.sort(key=lambda sym: (sym.end_line or sym.line) - sym.line)
    return hits[0]


def related_symbols(graph: Graph, sym: Symbol) -> tuple[list[Symbol], list[Symbol]]:
    """Direct callers and callees of ``sym`` in the indexed graph."""
    callees: list[Symbol] = []
    seen: set[str] = set()
    for name in sym.calls:
        candidates = [other for other in graph.symbols if other.name == name]
        candidates.sort(key=lambda other: other.file != sym.file)
        if candidates and candidates[0].name not in seen:
            callees.append(candidates[0])
            seen.add(candidates[0].name)
    callers = []
    caller_seen: set[tuple[str, str, int]] = set()
    for other in graph.symbols:
        key = (other.file, other.name, other.line)
        if key in caller_seen or key == (sym.file, sym.name, sym.line):
            continue
        if sym.name in other.calls:
            callers.append(other)
            caller_seen.add(key)
    return callers, callees


def failure_symbols(graph: Graph, error: str) -> list[Symbol]:
    """Symbols a verifier traceback names, file:line first, then identifiers."""
    chosen: list[Symbol] = []
    seen: set[tuple[str, str, int]] = set()

    def take(sym: Symbol | None) -> None:
        if sym is None or len(chosen) >= 6:
            return
        key = (sym.file, sym.name, sym.line)
        if key in seen:
            return
        seen.add(key)
        chosen.append(sym)

    files = {sym.file for sym in graph.symbols}
    for pattern in (_FILE_LINE, _PY_LINE):
        for match in pattern.finditer(error):
            line = int(match.group(2))
            for rel in _match_files(files, match.group(1)):
                take(symbol_covering(graph, rel, line))
    if len(chosen) < 6:
        for sym in sorted(graph.symbols, key=lambda item: len(item.name), reverse=True):
            if len(sym.name) < 3:
                continue
            if re.search(rf"\b{re.escape(sym.name)}\b", error):
                take(sym)
            if len(chosen) >= 6:
                break
    return chosen


def failure_context(graph: Graph, error: str) -> str:
    """The failing symbol plus its callers and callees, for a retry prompt.

    A traceback usually names the test, not the function under edit. When
    the named symbol lives in a test file, the callees and their callers
    are included so the retry still sees the production neighborhood.
    """
    primaries = failure_symbols(graph, error)
    if not primaries:
        return ("FAILING CONTEXT:\n"
                "The verifier output did not name a symbol in the graph.")
    ordered: list[Symbol] = []
    seen: set[tuple[str, str, int]] = set()

    def push(sym: Symbol) -> None:
        key = (sym.file, sym.name, sym.line)
        if key in seen or len(ordered) >= 8:
            return
        seen.add(key)
        ordered.append(sym)

    for sym in primaries:
        push(sym)
        callers, callees = related_symbols(graph, sym)
        for other in callees + callers:
            push(other)
        if is_test_rel(sym.file):
            for callee in callees:
                for caller in related_symbols(graph, callee)[0]:
                    push(caller)
        if len(ordered) >= 8:
            break
    lines = ["FAILING CONTEXT:"]
    for sym in ordered[:8]:
        callers, callees = related_symbols(graph, sym)
        caller_text = ", ".join(
            f"{item.name} ({item.file}:{item.line})" for item in callers[:6]
        ) or "none"
        callee_text = ", ".join(
            f"{item.name} ({item.file}:{item.line})" for item in callees[:6]
        ) or "none"
        lines.append(f"- {sym.kind} {sym.name} in {sym.file}:{sym.line}")
        lines.append(f"  callers: {caller_text}")
        lines.append(f"  callees: {callee_text}")
    return "\n".join(lines)
