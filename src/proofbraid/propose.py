"""The propose loop: retrieve -> ask -> verify in a temp copy -> save/evict.

Safety invariant: the real repo is NEVER written unless verification
passed AND the user passed --apply. By default this is dry-run: the
proposal is verified in a disposable copy and the outcome is reported.
Optional diff mode validates and applies all hunks in memory first.
A production change is accepted only when the repo's pre-existing tests
pass with any model-written tests quarantined. A new call or import that
the graph and the proposal cannot resolve fails the attempt.
File paths must stay inside the repo. Absolute paths, parent segments,
backslashes, and symlinks are rejected, and writes never follow a symlink
out of the tree.

All-partner wiring: the proposer is chosen by provider. "meta" (default)
is the primary path; "baseten" is the open-weights path; "fireworks" is
available as a proposer too; "all" cascades meta -> baseten -> fireworks
until one returns a proposal. Verification runs locally by default, or
in a Modal sandbox with --sandbox modal (falls back to local, and says
so, when Modal is not configured).
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import re
import shutil
import tempfile
from itertools import zip_longest
from pathlib import Path, PureWindowsPath

from . import aux_calls as aux_mod
from . import deps
from . import graph as graph_mod
from . import linecov, locate
from . import providers
from . import sandbox as sandbox_mod
from . import store, tamper, verify
from . import vectors as vectors_mod


def _refresh_vectors(graph) -> None:
    """Rebuild vector shards after a re-index. Never blocks the caller."""
    try:
        vectors_mod.build_vectors(graph)
    except Exception:
        pass

SYSTEM_PROMPT = (
    "You are a precise coding assistant. You will receive a task, the "
    "structurally related symbols, and the current contents of their files. "
    "Rewrite ONLY the files that need to change. Reply with a single JSON "
    "object: {\"files\": [{\"path\": \"relative/path.py\", \"content\": "
    "\"full new file content\"}]}. Do not invent functions, imports, or "
    "interfaces that are not in the files you were given. Return each file "
    "complete, preserving every byte you were shown outside the requested "
    "change."
)

MAX_RETRY = 5
RETRY_ERROR_LIMIT = 4000
FAILING_OUTPUT_LIMIT = 3000
LOCATE_TIMEOUT = 120  # a bug can make the suite hang
PROMPT_FILE_CHAR_CAP = 24_000
PROMPT_MAP_CHAR_CAP = 4_000
PROMPT_BODY_FILE_LIMIT = 4
PROMPT_SPANS_PER_FILE = 6

_COPY_SKIP_NAMES = {
    ".git",
    ".proofbraid",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
}

DIFF_SYSTEM_PROMPT = (
    "You are a precise coding assistant. You will receive a task, a "
    "file→skeleton→span localization (ranked files, signatures, and ±N "
    "edit windows), and must change ONLY what is needed. Reply with a "
    "single JSON object. Prefer unified diffs: {\"files\": [{\"path\": "
    "\"relative/path.py\", \"diff\": \"unified diff\"}]}. Each diff must "
    "contain exactly one --- a/path and +++ b/path header pair, followed "
    "by valid @@ hunk headers. Context and removed lines must match the "
    "current file exactly; @@ line numbers may be approximate. "
    "Alternatively use SEARCH/REPLACE edits: {\"files\": [{\"path\": "
    "\"relative/path.py\", \"edits\": [{\"old\": \"exact contiguous lines\", "
    "\"new\": \"replacement\"}]}]}. Each old string must match exactly once. "
    "Use /dev/null only as the old path for a new file; do not delete "
    "files. Include no prose outside the JSON object."
)

EDIT_WINDOW_RADIUS = 10
MUTANT_PROBE_DEFAULT = 3

# Provider label for changes that came from outside Proofbraid (``check``).
EXTERNAL = "external"


def split_lines(text: str) -> list[str]:
    """Lines with their endings, split only on CRLF, LF and CR.

    ``str.splitlines`` also splits on form feeds and Unicode separators,
    which would silently rewrite those characters as newlines.
    """
    return re.findall(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+", text)


def _bodies(lines: list[str]) -> list[str]:
    return [line.rstrip("\r\n") for line in lines]


def _parse_hunk_body(lines: list[str], start: int, lenient: bool = False
                     ) -> tuple[list[tuple[str, str]], int, int, int, bool]:
    """Parse hunk body lines.

    Returns (ops, next_index, old_count, new_count, no_final_newline). The
    flag is set when the new side ends with git's no-newline marker.
    """
    ops: list[tuple[str, str]] = []
    pos = start
    seen_old = 0
    seen_new = 0
    no_final_newline = False
    while pos < len(lines) and not lines[pos].startswith("@@"):
        line = lines[pos]
        if line == "\\ No newline at end of file":
            if ops and ops[-1][0] in " +":
                no_final_newline = True
            pos += 1
            continue
        if not line and lenient:
            if not any(lines[pos:]):
                break  # blank lines after the diff, not context
            line = " "  # models drop the space that marks a blank context line
        if not line or line[0] not in " +-":
            raise ValueError("malformed hunk line")
        marker, text = line[0], line[1:]
        ops.append((marker, text))
        if marker in " -":
            seen_old += 1
        if marker in " +":
            seen_new += 1
        pos += 1
    return ops, pos, seen_old, seen_new, no_final_newline


def _find_hunk_anchor(source: list[str], old_lines: list[str],
                      start_from: int, hinted: int | None
                      ) -> int:
    """Locate where a hunk's old lines begin. Prefer the @@ hint when valid.

    Content must match exactly. If the hint is wrong, search forward from
    ``start_from`` and require a unique match (Aider-style content anchor).
    """
    if not old_lines:
        if hinted is not None and start_from <= hinted <= len(source):
            return hinted
        return start_from

    def matches_at(index: int) -> bool:
        if index < 0 or index + len(old_lines) > len(source):
            return False
        return source[index:index + len(old_lines)] == old_lines

    if hinted is not None and hinted >= start_from and matches_at(hinted):
        return hinted

    hits = [
        i for i in range(start_from, len(source) - len(old_lines) + 1)
        if matches_at(i)
    ]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError("hunk context does not match the source")
    raise ValueError("hunk context matches multiple locations")


def apply_search_replace(original: str, edits: list) -> str:
    """Apply sequential exact SEARCH/REPLACE edits (Continue/OpenHands style).

    Each edit is ``{"old"|"search": ..., "new"|"replace": ...}``. Empty old
    creates a new file (original must be empty). Non-unique or missing
    matches fail closed. Indent-tolerant retry is allowed only when the
    normalized match is still unique.
    """
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty list")
    text = original
    for i, raw in enumerate(edits):
        if not isinstance(raw, dict):
            raise ValueError(f"edit {i}: must be an object")
        old = raw.get("old", raw.get("search"))
        new = raw.get("new", raw.get("replace"))
        if not isinstance(old, str) or not isinstance(new, str):
            raise ValueError(f"edit {i}: old/new must be strings")
        if old == "":
            if text:
                raise ValueError(f"edit {i}: empty old requires an empty file")
            text = new
            continue
        count = text.count(old)
        if count == 1:
            text = text.replace(old, new, 1)
            continue
        if count > 1:
            raise ValueError(f"edit {i}: search matches {count} locations")
        # Indent-tolerant unique match (Aider relative whitespace).
        old_lines = old.splitlines()
        new_lines = new.splitlines()
        src_lines = text.splitlines()
        hits = []
        for start in range(0, len(src_lines) - len(old_lines) + 1):
            window = src_lines[start:start + len(old_lines)]
            if not window:
                continue
            # Strip shared leading indent from both sides.
            def _norm(block: list[str]) -> list[str]:
                nonempty = [ln for ln in block if ln.strip()]
                if not nonempty:
                    return block
                prefix = min(len(ln) - len(ln.lstrip(" \t")) for ln in nonempty)
                return [ln[prefix:] if len(ln) >= prefix else ln for ln in block]
            if _norm(window) == _norm(old_lines):
                hits.append(start)
        if len(hits) != 1:
            hint = _similar_lines_hint(text, old)
            raise ValueError(
                f"edit {i}: search does not match uniquely"
                + (f"; closest:\n{hint}" if hint else ""))
        start = hits[0]
        # Preserve the file's indent from the first matched line.
        matched = src_lines[start:start + len(old_lines)]
        file_prefix = ""
        for ln in matched:
            if ln.strip():
                file_prefix = ln[:len(ln) - len(ln.lstrip(" \t"))]
                break
        rebuilt = []
        for ln in new_lines:
            if not ln.strip():
                rebuilt.append(ln)
            else:
                rebuilt.append(file_prefix + ln.lstrip(" \t")
                               if not ln.startswith(file_prefix) else ln)
        src_lines[start:start + len(old_lines)] = rebuilt
        newline = "\r\n" if "\r\n" in text else (
            "\r" if "\r" in text and "\n" not in text else "\n")
        text = newline.join(src_lines)
        if original.endswith(("\n", "\r")) and not text.endswith(("\n", "\r")):
            text += newline
    return text


def _similar_lines_hint(text: str, needle: str, limit: int = 3) -> str:
    """Short difflib hint for SEARCH misses (stdlib only)."""
    needle_lines = [ln for ln in needle.splitlines() if ln.strip()][:4]
    if not needle_lines:
        return ""
    best = difflib.get_close_matches(
        needle_lines[0], text.splitlines(), n=limit, cutoff=0.6)
    return "\n".join(best)


def apply_unified_diff(original: str, diff: str, lenient: bool = False) -> str:
    """Apply a unified diff with exact content match.

    @@ line numbers are used when they land on matching context; otherwise
    the hunk is anchored by unique exact content (no fuzzy matching).

    ``lenient`` is for diffs a model wrote. Models often miscount the lines in
    an @@ header or leave the numbers out while the code itself is right. Such
    a header is ignored, and the hunk must then match exactly one place.
    """
    if not isinstance(diff, str):
        raise ValueError("diff must be text")
    lines = _bodies(split_lines(diff))
    if (len(lines) < 3 or not lines[0].startswith("--- ")
            or not lines[1].startswith("+++ ")):
        raise ValueError("missing or malformed file headers")
    old_path = lines[0][4:].split("\t", 1)[0]
    new_path = lines[1][4:].split("\t", 1)[0]
    if not old_path or not new_path:
        raise ValueError("empty file header path")
    if new_path == "/dev/null":
        raise ValueError("file deletion is not supported")
    if old_path == "/dev/null" and original:
        raise ValueError("new file diff requires an empty source")
    if old_path != "/dev/null":
        old_name = old_path[2:] if old_path.startswith("a/") else old_path
        new_name = new_path[2:] if new_path.startswith("b/") else new_path
        if old_name != new_name:
            raise ValueError("file headers refer to different paths")

    raw_source = split_lines(original)
    source = _bodies(raw_source)
    newline = "\r\n" if "\r\n" in original else (
        "\r" if "\r" in original and "\n" not in original else "\n")
    result: list[str] = []  # lines with their endings
    no_final_newline = False
    source_pos = 0
    line_pos = 2
    last_anchor = -1
    hunk_count = 0
    hunk_re = re.compile(
        r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
    while line_pos < len(lines):
        match = hunk_re.fullmatch(lines[line_pos])
        if not match and not (lenient and lines[line_pos].startswith("@@")):
            if lenient and not any(lines[line_pos:]):
                break
            raise ValueError("malformed hunk header")
        ops, line_pos, seen_old, seen_new, no_final_newline = _parse_hunk_body(
            lines, line_pos + 1, lenient)
        trusted = False
        if match:
            old_start = int(match.group(1))
            old_count = int(match.group(2) or 1)
            new_count = int(match.group(4) or 1)
            if (old_start < (1 if old_count else 0)
                    or int(match.group(3)) < (1 if new_count else 0)):
                if not lenient:
                    raise ValueError("invalid hunk line position")
            elif seen_old != old_count or seen_new != new_count:
                if not lenient:
                    raise ValueError("hunk line counts do not match the header")
            else:
                trusted = True
        if not trusted and not seen_old and source:
            raise ValueError("insertion needs a valid @@ header or context lines")

        old_lines = [text for marker, text in ops if marker in " -"]
        hinted = None
        if trusted:  # an insertion goes after this many lines (0-based index)
            hinted = old_start if old_count == 0 else old_start - 1
        anchor = _find_hunk_anchor(source, old_lines, source_pos, hinted)
        if anchor < last_anchor:
            raise ValueError("hunks are not in ascending order")
        result.extend(raw_source[source_pos:anchor])
        source_pos = anchor
        for marker, text in ops:
            if marker in " -":
                if source_pos >= len(source) or source[source_pos] != text:
                    reason = "context line" if marker == " " else "removed line"
                    raise ValueError(f"{reason} does not match the source")
                if marker == " ":
                    result.append(raw_source[source_pos])
                source_pos += 1
            else:
                result.append(text + newline)
        last_anchor = anchor
        hunk_count += 1

    if not hunk_count:
        raise ValueError("diff contains no hunks")
    at_end = source_pos == len(source)
    result.extend(raw_source[source_pos:])
    # A line that was last without an ending needs one if text now follows it.
    result = [line if line.endswith(("\n", "\r")) else line + newline
              for line in result[:-1]] + result[-1:]
    if at_end and no_final_newline and result:
        result[-1] = result[-1].rstrip("\r\n")
    return "".join(result)


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    """Skip secrets, heavy caches, and symlinks when cloning into the sandbox."""
    skipped = set()
    for name in names:
        path = Path(directory) / name
        if (name in _COPY_SKIP_NAMES or name == ".env" or name.startswith(".env.")
                or path.is_symlink()):
            skipped.add(name)
    return skipped


def _unsafe_rel_reason(rel: object) -> str | None:
    """Why ``rel`` cannot name a file inside a repo, or None if the shape is safe."""
    if not isinstance(rel, str) or not rel or any(ch in rel for ch in "\0\n\r\\"):
        return "unsafe file path"
    path = Path(rel)
    windows_path = PureWindowsPath(rel)
    if (path.is_absolute() or windows_path.is_absolute() or windows_path.drive
            or ".." in path.parts or ".." in windows_path.parts or not path.parts):
        return "unsafe file path"
    # Directories the sandbox copy skips, plus git metadata. Verifying a
    # change there would not see the real tree, and applying it could write
    # hooks or secrets.
    for part in path.parts:
        if (part == ".git" or part in _COPY_SKIP_NAMES or part == ".env"
                or part.startswith(".env.")):
            return "unsafe file path"
    return None


def contained_path(root: Path, rel: str) -> Path | None:
    """Path of ``root/rel`` when it stays inside root and does not follow a symlink."""
    if _unsafe_rel_reason(rel):
        return None
    root_resolved = root.resolve()
    current = root_resolved
    for part in Path(rel).parts:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            return None
    try:
        resolved = current.resolve()
    except OSError:
        return None
    if resolved != root_resolved and root_resolved not in resolved.parents:
        return None
    return current


def _real_path_blocked(root: Path, rel: object) -> bool:
    if not isinstance(rel, str) or _unsafe_rel_reason(rel):
        return True
    return contained_path(root, rel) is None


def _write_inside(root: Path, rel: str, data: bytes) -> None:
    target = contained_path(root, rel)
    if target is None:
        raise ValueError("unsafe file path")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _file_for_prompt(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "(unreadable)"
    if len(text) <= PROMPT_FILE_CHAR_CAP:
        return text
    omitted = len(text) - PROMPT_FILE_CHAR_CAP
    return (
        text[:PROMPT_FILE_CHAR_CAP]
        + f"\n\n...[truncated {omitted} characters. This tail is still in the "
        "file. Do not drop it. Prefer a unified diff, or copy the omitted "
        "bytes from the repository unchanged.]\n"
    )


def _hashes(root: Path, files: list[str]) -> dict[str, str]:
    out = {}
    for rel in files:
        path = contained_path(root, rel)
        if path is not None and path.is_file():
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def build_prompt(task: str, spans: list[graph_mod.Symbol], root: Path,
                 graph: graph_mod.Graph | None = None,
                 window_radius: int = EDIT_WINDOW_RADIUS,
                 full_bodies: bool = False) -> str:
    """Hierarchical file → skeleton → ±N span packing (Agentless-style).

    1. Ranked files (from spans + optional file_rank).
    2. Budgeted signature / skeleton map.
    3. Edit windows (±radius) around top symbols. When ``full_bodies`` is
       true (``--full`` mode), dump complete file bodies so the model cannot
       drop an unseen tail.
    """
    parts = [f"TASK: {task}\n"]
    files: list[str] = []
    for sym in spans:
        if sym.file not in files:
            files.append(sym.file)
    if graph is not None:
        ranked = graph_mod.file_rank(graph, task, limit=max(8, len(files)))
        # Prefer retrieval order, then fill from file_rank.
        ordered = list(files)
        for rel in ranked:
            if rel not in ordered:
                ordered.append(rel)
        files = ordered

    parts.append("LOCALIZATION (files → skeleton → spans):")
    parts.append("FILES: " + ", ".join(files[:PROMPT_BODY_FILE_LIMIT + 4]
                                       or ["(none)"]))

    parts.append("\nREPO MAP (signatures, importance-ranked):")
    map_chars = 0
    for sym in spans:
        sig = graph_mod.signature_line(root, sym)
        calls = f"  calls: {', '.join(sym.calls)}" if sym.calls else ""
        line = f"- {sym.file}:{sym.line}  {sig}{calls}"
        if map_chars and map_chars + len(line) + 1 > PROMPT_MAP_CHAR_CAP:
            parts.append(
                f"...[map truncated at {PROMPT_MAP_CHAR_CAP} characters; "
                "prefer the ranked edit windows below]")
            break
        parts.append(line)
        map_chars += len(line) + 1

    body_files = files[:PROMPT_BODY_FILE_LIMIT]
    skipped = files[PROMPT_BODY_FILE_LIMIT:]
    if full_bodies:
        parts.append(
            "\nCURRENT FILES (return a complete replacement against these bytes):"
        )
    else:
        parts.append(
            f"\nEDIT WINDOWS (±{window_radius} lines around ranked symbols; "
            "return a unified diff or SEARCH/REPLACE edits against these bytes):"
        )
    shown_spans = [s for s in spans if s.file in body_files]
    by_file: dict[str, list[graph_mod.Symbol]] = {}
    for sym in shown_spans:
        by_file.setdefault(sym.file, []).append(sym)
    for rel in body_files:
        syms = by_file.get(rel) or []
        path = root / rel
        try:
            n_lines = len(path.read_text(encoding="utf-8",
                                         errors="replace").splitlines())
        except OSError:
            n_lines = 0
        if full_bodies or (not syms) or (n_lines and n_lines <= window_radius * 4):
            parts.append(f"\n--- {rel} ---\n{_file_for_prompt(path)}")
            continue
        coverage = 0
        windows = []
        for sym in syms[:PROMPT_SPANS_PER_FILE]:
            start, end, text = graph_mod.span_window(
                root, sym, radius=window_radius)
            coverage += max(0, end - start + 1)
            windows.append((sym, start, end, text))
        if n_lines and coverage >= max(n_lines * 0.8, n_lines - 5):
            parts.append(f"\n--- {rel} ---\n{_file_for_prompt(path)}")
            continue
        parts.append(f"\n--- {rel} ---")
        for sym, start, end, text in windows:
            if len(text) > PROMPT_FILE_CHAR_CAP:
                text = text[:PROMPT_FILE_CHAR_CAP] + "\n...[truncated]"
            parts.append(
                f"# span {sym.kind} {sym.name} lines {start}-{end}\n{text}"
            )
    if skipped:
        parts.append(
            "\nSIGNATURE-ONLY (no body; edit only if the map is enough, "
            "else keep unchanged): " + ", ".join(skipped)
        )
        if graph is not None:
            for rel in skipped[:3]:
                skel = graph_mod.skeleton_for_file(root, graph, rel)
                if skel:
                    parts.append(f"  {rel}: " + " | ".join(skel[:6]))
    return "\n".join(parts)


def retrieve_for_task(root: Path, task: str,
                      graph: graph_mod.Graph | None = None,
                      suspects: list[graph_mod.Symbol] = ()) -> tuple[
        graph_mod.Graph, list[graph_mod.Symbol], dict]:
    """Index if needed, retrieve spans, and return a measurement report.

    ``suspects`` are functions that failing tests point at, best first.
    """
    root = root.resolve()
    graph = graph or graph_mod.load_graph(root) or graph_mod.index_repo(root)
    stale = graph_mod.stale_files(graph, root)
    if stale:
        graph, changed = graph_mod.reindex_dirty(graph, root, stale)
        graph_mod.save_graph(graph)
        try:
            vectors_mod.build_vectors(graph, dirty=changed)
        except Exception:
            _refresh_vectors(graph)
    try:
        spans, report = vectors_mod.retrieve_hybrid_report(graph, task, root)
    except Exception:
        spans = graph_mod.retrieve_spans(graph, task)
        report = graph_mod.explain_retrieval(
            graph, task, spans, mode="lexical")
    named = graph_mod.named_symbols(graph, task)
    first: list[graph_mod.Symbol] = []
    # What the task names, and what its failing tests run, outrank what
    # merely resembles its words. Neither source is always right, so take turns.
    for pair in zip_longest(named[:8], suspects[:8]):
        first += [sym for sym in pair if sym is not None and sym not in first]
    if first:
        spans = (first + [sym for sym in spans if sym not in first])[:max(12, len(first))]
        report = graph_mod.explain_retrieval(
            graph, task, spans, mode=report.get("mode", "lexical"))
        report["named"] = [f"{sym.file}:{sym.name}" for sym in named[:8]]
        report["suspects"] = [f"{sym.file}:{sym.name}" for sym in suspects[:8]]
    spans = spans or graph.symbols[:12]
    if spans and report.get("total", 0) == 0:
        report = graph_mod.explain_retrieval(
            graph, task, spans, mode=report.get("mode", "lexical"))
    report["files"] = graph_mod.file_rank(graph, task)
    return graph, spans, report


def _failing_now(root: Path, graph: graph_mod.Graph, sandbox: str) -> dict | None:
    """What the current failing tests point at; None when nothing is known."""
    if not verify.has_tests(root):
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="proofbraid-locate-") as tmp:
            copy = Path(tmp) / "repo"
            shutil.copytree(root, copy, ignore=_copy_ignore)
            return locate.suspects(
                copy, graph, sandbox_mod.suite_runner(
                    copy, sandbox, timeout=LOCATE_TIMEOUT))
    except (OSError, RuntimeError, ValueError):
        return None  # only a hint: the proposal is verified either way


def run_propose(root: Path, task: str, apply: bool = False,
                provider: str = "meta", sandbox: str = "local",
                diff: bool = True, retry: int = 1,
                mutant_probe: int = 0,
                allow_empty_oracle: bool = False,
                min_coverage: float = 0, strict_tests: bool = False,
                locate_fault: bool = True) -> dict:
    """Run one propose cycle with up to `retry` attempts (clamped to 1..5).

    Diff mode is the default (Agentless/Aider). Pass ``diff=False`` for
    full-file JSON. SEARCH/REPLACE ``edits`` are auto-detected per file.
    Returns a report dict; never raises for proposal failures — failures
    are reported, so the CLI can print them. ``locate_fault`` runs the current
    tests first and shows the model what the failing ones execute.
    """
    retry = max(1, min(int(retry), MAX_RETRY))
    root = root.resolve()
    graph, spans, retrieval = retrieve_for_task(root, task)
    failing = _failing_now(root, graph, sandbox) if locate_fault else None
    if failing:
        graph, spans, retrieval = retrieve_for_task(
            root, task, graph, failing["symbols"])
        retrieval["failing_tests"] = failing["failing"]
    prompt = build_prompt(task, spans, root, graph=graph, full_bodies=not diff)
    if failing:
        prompt += (
            f"\n\nTESTS THAT FAIL NOW ({failing['failing']} failing, "
            f"{failing['passing']} passing). Fix the cause in the code; do not "
            f"edit the tests:\n{failing['output'][-FAILING_OUTPUT_LIMIT:]}")
    mode = "diff" if diff else "full"
    system = DIFF_SYSTEM_PROMPT if diff else SYSTEM_PROMPT

    if provider == "all":
        chain = ["meta", "baseten", "fireworks"]
    elif provider in providers.PROVIDERS:
        chain = [provider]
    else:
        return {"ok": False,
                "error": f"unknown provider {provider!r}",
                "provider_attempts": [], "mode": mode,
                "retrieval": retrieval}
    proposal = None
    attempts: list[dict] = []
    provider_used = None
    for name in chain:
        try:
            proposal = providers.chat_json(name, system, prompt)
            provider_used = name
            break
        except providers.ProviderError as exc:
            attempts.append({"provider": name, "error": str(exc)})
    if proposal is None:
        # A single provider should say why it failed. "all providers failed"
        # is only accurate for the cascade.
        if len(attempts) == 1:
            error = attempts[0]["error"]
        else:
            error = "all providers failed"
        return {"ok": False, "error": error,
                "provider_attempts": attempts, "mode": mode,
                "retrieval": retrieval}
    # Snapshot usage now: the aux call later would overwrite LAST_USAGE.
    usage = dict(providers.LAST_USAGE)
    base = {"provider": provider_used, "provider_attempts": attempts,
            "mode": mode, "retrieval": retrieval}
    log: list[dict] = []
    files: list = []
    last_error = ""
    report: dict = {}
    for number in range(1, retry + 1):
        if number > 1:
            # Same provider as attempt 1; never switch between retries.
            try:
                proposal = providers.chat_json(
                    provider_used, system,
                    build_retry_prompt(prompt, last_error, diff, graph, root))
            except providers.ProviderError as exc:
                report = {"ok": False, "error": str(exc), **base, "usage": usage}
                log.append({"attempt": number, "ok": False,
                            "error": str(exc)[:RETRY_ERROR_LIMIT]})
                continue
            usage = dict(providers.LAST_USAGE)
        files = proposal.get("files", []) if isinstance(proposal, dict) else []
        report = _attempt(
            root, task, files, diff, sandbox, apply,
            {**base, "usage": usage}, number, graph,
            mutant_probe=mutant_probe,
            allow_empty_oracle=allow_empty_oracle,
            min_coverage=min_coverage, strict_tests=strict_tests,
        )
        if report["ok"]:
            log.append({"attempt": number, "ok": True})
            break
        last_error = ("\n".join(report["failures"]) if report.get("failures")
                      else report["error"])
        log.append({"attempt": number, "ok": False,
                    "error": last_error[:RETRY_ERROR_LIMIT]})
        if report.pop("_fatal", False):
            break
    hashes = report.pop("_hashes", {})
    diff_text = report.pop("_diff", "")
    oracle_name = report.pop("_oracle", "")
    if not report["ok"] and ("failures" in report or retry > 1):
        store.record_hypothesis(
            root, task, report.get("files", []), hashes, verified=False,
            failures=report.get("failures") or [report["error"]],
            attempts_used=len(log),
            diff=diff_text,
            oracle=oracle_name,
        )
    if oracle_name:
        report["oracle"] = oracle_name
    report.setdefault("retrieval", retrieval)
    report.update(attempts_used=len(log), attempts=log)
    return report


def build_retry_prompt(prompt: str, error: str, diff: bool,
                       graph: graph_mod.Graph,
                       root: Path | None = None) -> str:
    """Ask for a corrected proposal without resending the rejected JSON.

    The original prompt still carries the current files. The follow-up adds
    the symbol the verifier named, its callers and callees, symbol-scoped
    SA snippets around lint/traceback locations, and the verifier output.
    The rejected file body is not repeated.
    """
    kind = ("unified diffs or SEARCH/REPLACE edits" if diff
            else "full file contents")
    context = graph_mod.failure_context(graph, error)
    scoped = ""
    if root is not None:
        scoped = graph_mod.symbol_scoped_diagnostics(graph, root, error)
    extra = f"\n{scoped}\n" if scoped else "\n"
    return (
        f"{prompt}\n\nTHE PREVIOUS PROPOSAL FAILED VERIFICATION.\n"
        f"{context}{extra}"
        f"VERIFICATION OUTPUT:\n{error[:RETRY_ERROR_LIMIT]}\n\n"
        f"Fix the reported problem and return a corrected proposal as "
        f"{kind}, in exactly the same JSON format as before. Any diff or "
        f"edit must apply to the ORIGINAL repository files shown above."
    )


DIFF_STORE_LIMIT = 100_000


def _unified_diff(root: Path, contents: dict[str, str | None]) -> str:
    """Unified diff of a proposal against the real repo, capped for storage."""
    chunks = []
    for rel in sorted(contents):
        src = contained_path(root, rel)
        old = ""
        if src is not None and src.is_file():
            old = src.read_bytes().decode("utf-8", errors="replace")
        new = contents[rel]
        for line in difflib.unified_diff(
                split_lines(old), split_lines(new or ""),
                fromfile=f"a/{rel}",
                tofile="/dev/null" if new is None else f"b/{rel}"):
            chunks.append(line)
            if not line.endswith(("\n", "\r")):
                chunks.append("\n\\ No newline at end of file\n")
    text = "".join(chunks)
    if len(text) <= DIFF_STORE_LIMIT:
        return text
    return text[:DIFF_STORE_LIMIT] + "\n...[diff truncated]\n"


def _content_hashes(contents: dict[str, str | None]) -> dict[str, str]:
    return {
        rel: hashlib.sha256(text.encode("utf-8")).hexdigest()
        for rel, text in contents.items() if text is not None
    }


def _commit_files(root: Path, updates: dict[str, bytes]) -> None:
    """Write every file or none: roll back if any write fails."""
    targets: list[tuple[Path, bytes, bytes | None]] = []
    for rel, data in updates.items():
        dest = contained_path(root, rel)
        if dest is None:
            raise ValueError(f"refusing to write outside the repo: {rel}")
        targets.append((dest, data, dest.read_bytes() if dest.is_file() else None))
    done: list[tuple[Path, bytes | None]] = []
    try:
        for dest, data, before in targets:
            dest.parent.mkdir(parents=True, exist_ok=True)
            done.append((dest, before))
            dest.write_bytes(data)
    except OSError:
        for dest, before in reversed(done):
            try:
                if before is None:
                    dest.unlink(missing_ok=True)
                else:
                    dest.write_bytes(before)
            except OSError:
                pass  # keep restoring the rest; the original error is raised
        raise


def _quarantine_tests(real_root: Path, tmp_path: Path, rels: list[str]) -> None:
    """Put the pre-existing tests/hooks back and drop ones the proposal added."""
    for rel in rels:
        dest = contained_path(tmp_path, rel)
        if dest is None:
            continue
        src = contained_path(real_root, rel)
        if src is not None and src.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(src.read_bytes())
        elif dest.is_file():
            dest.unlink()


def _stage(tmp_path: Path, rel: str, text: str | None) -> None:
    """Write one proposed file into the copy; ``None`` deletes it."""
    if text is not None:
        _write_inside(tmp_path, rel, text.encode("utf-8"))
        return
    target = contained_path(tmp_path, rel)
    if target is not None:
        target.unlink(missing_ok=True)


def _restore_tests(tmp_path: Path, contents: dict[str, str | None],
                   rels: list[str]) -> None:
    for rel in rels:
        if rel in contents:
            _stage(tmp_path, rel, contents[rel])


def _oracle_quarantine_rels(real_root: Path, changed: list[str],
                            prod_rels: list[str]) -> list[str]:
    """Oracle paths to reset for the acceptance run.

    When production files change, reset every pre-existing test/hook in the
    repo (SWE-bench graded-file reset), not only the paths the proposal
    listed. Proposal-added oracle files are included so they are removed
    for the baseline pass.
    """
    if not prod_rels:
        return [rel for rel in changed if graph_mod.is_test_rel(rel)]
    rels = set(graph_mod.oracle_rels(real_root))
    for rel in changed:
        if graph_mod.is_test_rel(rel):
            rels.add(rel)
    return sorted(rels)


def _entry_format(entry: dict) -> str:
    """Detect per-file edit format: delete | diff | edits | content."""
    if entry.get("delete") is True:
        return "delete"
    if isinstance(entry.get("edits"), list):
        return "edits"
    if isinstance(entry.get("diff"), str):
        return "diff"
    if isinstance(entry.get("content"), str):
        return "content"
    return "unknown"


def _apply_entry(original: str, entry: dict, prefer_diff: bool,
                 allow_delete: bool = False, lenient: bool = False
                 ) -> str | None:
    """Materialize one file entry into new contents (None = deleted)."""
    kind = _entry_format(entry)
    if kind == "delete":
        if not allow_delete:
            raise ValueError("file deletion is not supported")
        return None
    if kind == "edits":
        return apply_search_replace(original, entry["edits"])
    if kind == "diff":
        return apply_unified_diff(original, entry["diff"], lenient=lenient)
    if kind == "content":
        if prefer_diff:
            raise ValueError(
                "full content entry in diff mode; use diff or edits")
        return entry["content"]
    raise ValueError("entry needs diff, edits, or content")


_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _callee(node: ast.AST) -> str:
    """Last name of a decorator or call: ``pytest.mark.skip(...)`` -> skip."""
    if isinstance(node, ast.Call):
        node = node.func
    return (node.attr if isinstance(node, ast.Attribute)
            else node.id if isinstance(node, ast.Name) else "")


def _is_skip(node: ast.AST) -> bool:
    return _callee(node).lower() in {
        "skip", "skipif", "skipunless", "xfail", "expectedfailure",
        "skiptest", "importorskip"}


def _assertion_count(func: ast.AST) -> int:
    """Assertions in a test. ``assert True`` and other constants do not count."""
    return sum(
        (isinstance(node, ast.Assert) and not isinstance(node.test, ast.Constant))
        or (isinstance(node, ast.Call)
            and (_callee(node).lower().startswith("assert")
                 or _callee(node) in {"raises", "warns", "fail"}))
        for node in ast.walk(func))


def _test_facts(text: str) -> dict[str, tuple[int, bool]]:
    """``{name or Class.name: (assertions, skipped)}`` for one test file."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return {}
    module_skip = any(
        isinstance(node, ast.Assign)
        and any(getattr(target, "id", "") == "pytestmark" for target in node.targets)
        and any(_is_skip(child) for child in ast.walk(node.value))
        for node in tree.body)
    facts: dict[str, tuple[int, bool]] = {}

    def add(prefix: str, func: ast.AST, skipped: bool) -> None:
        skipped = skipped or any(map(_is_skip, func.decorator_list)) or any(
            isinstance(node, ast.Call) and _is_skip(node) for node in ast.walk(func))
        facts[prefix + func.name] = (_assertion_count(func), skipped)

    for node in tree.body:
        if isinstance(node, _FUNCS) and node.name.startswith("test"):
            add("", node, module_skip)
        elif isinstance(node, ast.ClassDef):
            skipped = module_skip or any(map(_is_skip, node.decorator_list))
            for item in node.body:
                if isinstance(item, _FUNCS) and item.name.startswith("test"):
                    add(f"{node.name}.", item, skipped)
    return facts


def _count_collected_tests(root: Path) -> int:
    """Cheap count of unittest/pytest-style test functions in the tree."""
    total = 0
    for path in graph_mod.iter_python_files(root):
        if graph_mod.is_test_rel(path.relative_to(root).as_posix()):
            total += len(_test_facts(
                path.read_text(encoding="utf-8", errors="replace")))
    return total


def _test_changes(root: Path, contents: dict[str, str | None]
                  ) -> dict[str, list[str]]:
    """Existing tests the change removes or weakens; empty when none.

    A test moved to another changed file is not removed. Fewer assertions can
    be a fair refactor, so this is evidence for a reviewer, not proof.
    """
    before: dict[tuple[str, str], tuple[int, bool]] = {}
    after: dict[tuple[str, str], tuple[int, bool]] = {}
    for rel, text in contents.items():
        if not rel.endswith(".py") or not graph_mod.is_test_rel(rel):
            continue
        src = contained_path(root, rel)
        if src is not None and src.is_file():
            old = src.read_text(encoding="utf-8", errors="replace")
            before.update({(rel, k): v for k, v in _test_facts(old).items()})
        after.update({(rel, k): v for k, v in _test_facts(text or "").items()})
    moved = {name: facts for (_rel, name), facts in after.items()}
    removed, weakened = [], []
    for key, (asserts, skipped) in sorted(before.items()):
        now = after.get(key) or moved.get(key[1])
        if now is None:
            removed.append(key[1])
        elif now[1] and not skipped:
            weakened.append(f"{key[1]}: now skipped")
        elif now[0] < asserts:
            weakened.append(f"{key[1]}: assertions {asserts} -> {now[0]}")
    return {key: value for key, value in
            (("removed_tests", removed), ("weakened_tests", weakened)) if value}


def _edited_failing_tests(failures: list[str], test_rels: list[str]) -> list[str]:
    """Failing tests, when the change edits the file of every one of them."""
    text = "\n".join(failures)
    found = {}
    for name in re.findall(r"^(?:FAILED|ERROR) ([^\s(]\S*)", text, re.MULTILINE):
        found[name] = name.split("::")[0] in test_rels
    for name in re.findall(r"^(?:FAIL|ERROR): \S+ \((.+?)\)", text, re.MULTILINE):
        found[name] = any(Path(rel).stem in name.split(".") for rel in test_rels)
    return sorted(found) if found and all(found.values()) else []


def _change_evidence(root: Path, contents: dict[str, str | None]) -> dict:
    """Facts about the change that a reviewer should see either way."""
    evidence: dict = _test_changes(root, contents)
    config, _ = tamper.config_changes(root, contents, graph_mod.is_test_config_rel)
    aware = tamper.test_aware_code(root, contents, graph_mod.is_test_rel)
    aware += tamper.hardcoded_answers(
        root, contents, graph_mod.is_test_rel,
        [rel for rel in graph_mod.oracle_rels(root) if rel.endswith(".py")])
    evidence.update({key: value for key, value in (
        ("test_config_changed", config), ("test_aware_code", aware)) if value})
    before, after = deps.declared(
        root, {rel: text or "" for rel, text in contents.items()})
    if after - before:
        evidence["new_dependencies"] = [
            {"name": name, "installed": deps.installed(name)}
            for name in sorted(after - before)]
    return evidence


def _measure_coverage(root: Path, tmp_path: Path,
                      contents: dict[str, str | None], sandbox: str,
                      tolerate_failures: bool = False) -> dict:
    changed = {}
    for rel, text in contents.items():
        if text is None or not rel.endswith(".py") or graph_mod.is_test_rel(rel):
            continue
        src = contained_path(root, rel)
        old = (src.read_bytes().decode("utf-8", "replace")
               if src is not None and src.is_file() else "")
        changed[rel] = linecov.changed_lines(old, text)
    run = (sandbox_mod.suite_runner(tmp_path, sandbox)
           if verify.has_tests(tmp_path) else None)
    return linecov.measure(tmp_path, changed, run, tolerate_failures)


def _mutant_probe(tmp_path: Path, root: Path, changed: list[str],
                  graph: graph_mod.Graph, n: int,
                  sandbox: str, apply: bool) -> dict:
    """Apply cheap AST mutants to changed production files; count kills.

    Soft signal only: returns ``{probed, killed, rate}``. Never invents
    assertions. Mutants: flip Compare ops and ±1 on small int constants.
    """
    import copy

    prod = [rel for rel in changed
            if rel.endswith(".py") and not graph_mod.is_test_rel(rel)]
    if n <= 0 or not prod:
        return {"probed": 0, "killed": 0, "rate": None}
    probed = 0
    killed = 0
    for rel in prod:
        if probed >= n:
            break
        path = contained_path(tmp_path, rel)
        if path is None or not path.is_file():
            continue
        original = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(original)
        except SyntaxError:
            continue
        mutants: list[ast.AST] = []

        class FlipCompare(ast.NodeTransformer):
            changed = False

            def visit_Compare(self, node):  # noqa: N802
                self.generic_visit(node)
                if self.changed or not node.ops:
                    return node
                swap = {
                    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
                    ast.Lt: ast.GtE, ast.LtE: ast.Gt,
                    ast.Gt: ast.LtE, ast.GtE: ast.Lt,
                }
                op_t = type(node.ops[0])
                if op_t not in swap:
                    return node
                self.changed = True
                node = copy.deepcopy(node)
                node.ops[0] = swap[op_t]()
                return node

        class FlipAddSub(ast.NodeTransformer):
            changed = False

            def visit_BinOp(self, node):  # noqa: N802
                self.generic_visit(node)
                if self.changed:
                    return node
                if isinstance(node.op, ast.Add):
                    self.changed = True
                    node = copy.deepcopy(node)
                    node.op = ast.Sub()
                    return node
                if isinstance(node.op, ast.Sub):
                    self.changed = True
                    node = copy.deepcopy(node)
                    node.op = ast.Add()
                    return node
                return node

        class PlusOne(ast.NodeTransformer):
            changed = False

            def visit_Constant(self, node):  # noqa: N802
                if self.changed:
                    return node
                if isinstance(node.value, int) and abs(node.value) < 100:
                    self.changed = True
                    return ast.copy_location(
                        ast.Constant(node.value + 1), node)
                return node

        for transformer in (FlipAddSub(), FlipCompare(), PlusOne()):
            mutant_tree = transformer.visit(copy.deepcopy(tree))
            if getattr(transformer, "changed", False):
                mutants.append(mutant_tree)
        for mutant in mutants:
            if probed >= n:
                break
            try:
                text = ast.unparse(mutant) + "\n"
            except Exception:
                continue
            if text == original:
                continue
            path.write_text(text, encoding="utf-8")
            probed += 1
            try:
                failures, _via = sandbox_mod.verify_in_sandbox(
                    tmp_path, sandbox=sandbox, lint_paths=[rel], apply=apply)
            except (FileNotFoundError, RuntimeError, ValueError):
                failures = ["sandbox error"]
            if failures:
                killed += 1
            path.write_text(original, encoding="utf-8")
    rate = (killed / probed) if probed else None
    return {"probed": probed, "killed": killed, "rate": rate}


def apply_verified_hypothesis(root: Path, hypothesis_id: str,
                              allow_empty_oracle: bool = False) -> dict:
    """Apply a previously verified hypothesis's stored diff to the real repo.

    Used by MCP ``apply_verified_change`` so dry-run propose and apply are
    separate tools (one risk level each). Each resulting file must hash to
    exactly the bytes that were verified; otherwise nothing is written.
    """
    from . import patch as patch_mod

    root = root.resolve()
    hyps = store.load_hypotheses(root)
    hyp = next((h for h in hyps if h.id == hypothesis_id), None)
    if hyp is None:
        return {"ok": False, "error": f"unknown hypothesis {hypothesis_id!r}"}

    def refuse(error: str) -> dict:
        return {"ok": False, "applied": False, "error": error,
                "hypothesis": hypothesis_id}

    if not hyp.verified:
        return refuse(f"hypothesis {hypothesis_id!r} is not verified")
    if hyp.oracle.startswith("compile_lint") and not allow_empty_oracle:
        return refuse("vacuous oracle: this hypothesis was accepted without "
                      "any pre-existing tests; add tests and verify again")
    updates: dict[str, bytes] = {}
    try:
        diffs = {entry["path"]: entry["diff"]
                 for entry in patch_mod.split_patch(hyp.diff)} if hyp.diff else {}
        if not set(diffs) <= set(hyp.files):
            return refuse("stored diff touches files the hypothesis does not list")
        for rel in hyp.files:
            dest = contained_path(root, rel)
            if dest is None:
                return refuse(f"unsafe path in hypothesis: {rel}")
            original = dest.read_bytes().decode("utf-8") if dest.is_file() else ""
            updated = (apply_unified_diff(original, diffs[rel])
                       if rel in diffs else original).encode("utf-8")
            if hashlib.sha256(updated).hexdigest() != hyp.hashes.get(rel):
                return refuse(f"{rel} changed since verification; the result "
                              "would not match the verified bytes. Verify again")
            updates[rel] = updated
        _commit_files(root, updates)
    except (OSError, UnicodeError, ValueError) as exc:
        return refuse(f"could not apply hypothesis (repo changed since "
                      f"verification?): {exc}")
    graph = graph_mod.index_repo(root)
    graph_mod.save_graph(graph)
    _refresh_vectors(graph)
    return {"ok": True, "applied": True, "hypothesis": hypothesis_id,
            "files": list(updates)}


def _attempt(root: Path, task: str, files, diff: bool, sandbox: str,
             apply: bool, base: dict, attempt: int,
             graph: graph_mod.Graph, mutant_probe: int = 0,
             allow_empty_oracle: bool = False, coverage: bool = False,
             min_coverage: float = 0, strict_tests: bool = False,
             allow_known_failures: bool = False,
             allow_test_updates: bool = False) -> dict:
    """Stage one proposal in a fresh temp copy and verify it. Records and
    applies only on a verified pass; failures are left to the caller."""
    provider_used = base["provider"]
    attempts = base["provider_attempts"]
    usage = base["usage"]
    mode = base["mode"]
    if not isinstance(files, list) or not files:
        return {"ok": False, "error": "model returned no files", **base}
    for entry in files:
        rel = entry.get("path", "") if isinstance(entry, dict) else ""
        if not isinstance(rel, str) or _real_path_blocked(root, rel):
            continue
        target = contained_path(root, rel)
        if target is None:
            continue
        if ((graph_mod.is_hook_rel(rel) or tamper.shadows_runner(rel))
                and not target.is_file()):
            return {"ok": False,
                    "error": f"proposal adds protected file {rel!r}",
                    "provider": provider_used, "provider_attempts": attempts,
                    "usage": usage, "mode": mode}

    # Verify in a disposable copy, never the real repo.
    with tempfile.TemporaryDirectory(prefix="proofbraid-") as tmp:
        tmp_path = Path(tmp) / "repo"
        shutil.copytree(root, tmp_path, ignore=_copy_ignore)
        # Untouched copy to compare with; tools must not write to the real repo.
        base_path = Path(tmp) / "base"
        shutil.copytree(root, base_path, ignore=_copy_ignore)
        changed = []
        new_contents: dict[str, str | None] = {}
        for entry in files:
            rel = entry.get("path", "") if isinstance(entry, dict) else ""
            label = rel if isinstance(rel, str) and rel else "<unknown>"
            kind = _entry_format(entry) if isinstance(entry, dict) else "unknown"
            err_prefix = {
                "diff": "malformed diff",
                "edits": "malformed edits",
                "content": "unsafe or empty file entry",
            }.get(kind, "malformed proposal")
            if not isinstance(entry, dict) or _real_path_blocked(root, rel):
                return {"ok": False,
                        "error": f"{err_prefix} for {label}: unsafe file path",
                        "provider": provider_used, "provider_attempts": attempts,
                        "usage": usage, "mode": mode}
            if rel in new_contents:
                return {"ok": False,
                        "error": f"{err_prefix} for {rel}: duplicate file entry",
                        "provider": provider_used, "provider_attempts": attempts,
                        "usage": usage, "mode": mode}
            target = tmp_path / rel
            try:
                original = (target.read_bytes().decode("utf-8")
                            if target.exists() else "")
                new_contents[rel] = _apply_entry(
                    original, entry, prefer_diff=diff,
                    allow_delete=provider_used == EXTERNAL,
                    lenient=provider_used != EXTERNAL)
            except (OSError, UnicodeError, ValueError) as exc:
                return {"ok": False,
                        "error": f"{err_prefix} for {rel}: {exc}",
                        "provider": provider_used, "provider_attempts": attempts,
                        "usage": usage, "mode": mode}
        for rel, content in new_contents.items():
            try:
                _stage(tmp_path, rel, content)
            except (OSError, ValueError) as exc:
                return {"ok": False,
                        "error": f"malformed proposal for {rel}: {exc}",
                        "provider": provider_used, "provider_attempts": attempts,
                        "usage": usage, "mode": mode}
            changed.append(rel)
        diff_text = _unified_diff(root, new_contents)
        if (not diff_text and provider_used != EXTERNAL
                and all((root / rel).is_file() for rel in new_contents)):
            return {"ok": False,
                    "error": "the proposal changes nothing: every new line is "
                             "the same as the line it replaces",
                    "provider": provider_used, "provider_attempts": attempts,
                    "usage": usage, "mode": mode}
        content_hashes = _content_hashes(new_contents)
        evidence = _change_evidence(root, new_contents)
        unresolved = graph_mod.unresolved_references(
            root, graph, {rel: text or "" for rel, text in new_contents.items()})
        if unresolved:
            return {"ok": False, "verified": False, "files": changed,
                    "failures": unresolved, "provider": provider_used,
                    "provider_attempts": attempts, "usage": usage,
                    "mode": mode, "_hashes": content_hashes,
                    "_diff": diff_text, "_oracle": "unresolved_references",
                    **evidence}

        # What was staged when the last check ran; only these bytes are applied.
        tested: dict[str, bytes | None] = {}

        def _staged_bytes() -> dict[str, bytes | None]:
            found = {}
            for rel in changed:
                path = contained_path(tmp_path, rel)
                found[rel] = (path.read_bytes()
                              if path is not None and path.is_file() else None)
            return found

        def _checked():
            tested.clear()
            tested.update(_staged_bytes())
            failures, via = _run_checks()
            rewritten = [rel for rel, data in _staged_bytes().items()
                         if data != tested[rel]]
            if failures is not None and rewritten:
                failures = [*failures, "the checks rewrote changed files, so the "
                            "result is not about this change: "
                            + ", ".join(rewritten)]
            return failures, via

        def _run_checks():
            try:
                failures, via = sandbox_mod.verify_in_sandbox(
                    tmp_path, sandbox=sandbox, lint_paths=changed, apply=apply,
                    base=base_path)
                if (allow_known_failures and failures
                        and all(f.startswith("tests failed:") for f in failures)):
                    known = verify.known_failures(
                        tmp_path, sandbox_mod.suite_runner(tmp_path, sandbox),
                        base_path, sandbox_mod.suite_runner(base_path, sandbox))
                    if known:
                        evidence["known_failures"] = known
                        failures = []
                return failures, via
            except (FileNotFoundError, RuntimeError, ValueError) as exc:
                return None, str(exc)

        def _rejected(failures: list[str], via: str, oracle_name: str) -> dict:
            return {"ok": False, "verified": False, "files": changed,
                    "failures": failures, "provider": provider_used,
                    "verified_via": via, "provider_attempts": attempts,
                    "usage": usage, "mode": mode, "_hashes": content_hashes,
                    "_diff": diff_text, "_oracle": oracle_name,
                    **evidence}

        touched = [*evidence.get("removed_tests", []),
                   *evidence.get("weakened_tests", []),
                   *(f"{rel}: test configuration changed"
                     for rel in evidence.get("test_config_changed", [])),
                   *evidence.get("test_aware_code", [])]
        if strict_tests and touched:
            return _rejected(
                ["the change can influence its own tests:\n" + "\n".join(touched)],
                "static", "strict_tests")

        # Nobody has reviewed a model's proposal, and it can simply try again.
        aware = evidence.get("test_aware_code", [])
        if aware and provider_used != EXTERNAL:
            return _rejected(
                ["the change targets the tests instead of the behaviour:\n"
                 + "\n".join(aware)], "static", "test_aware_code")

        test_rels = [rel for rel in changed if graph_mod.is_test_rel(rel)]
        prod_rels = [rel for rel in changed if rel not in test_rels]
        # The rules in force before the change judge it; its own come second.
        _, config_rels = tamper.config_changes(
            root, new_contents, graph_mod.is_test_config_rel)
        quarantine_rels = [
            *_oracle_quarantine_rels(root, changed, prod_rels), *config_rels]
        if prod_rels and quarantine_rels:
            _quarantine_tests(root, tmp_path, quarantine_rels)
        checked = _checked()
        if checked[0] is None:
            return {"ok": False, "error": checked[1],
                    "provider": provider_used, "mode": mode, "_fatal": True}
        failures, via = checked
        if failures:
            oracle_name = ("test_edit_on_unchanged_code"
                           if test_rels and not prod_rels else "pre_existing_tests")
            if not test_rels and not verify.has_tests(root):
                oracle_name = "compile_lint"
            conflicting = _edited_failing_tests(failures, test_rels)
            if prod_rels and conflicting:
                evidence["conflicting_tests"] = conflicting
            # A person accepted the edited tests; they must still all pass.
            updated = (allow_test_updates and "conflicting_tests" in evidence
                       and all(f.startswith("tests failed:") for f in failures))
            if not updated:
                return _rejected(failures, via, oracle_name)
        model_oracle_rels = [rel for rel in [*test_rels, *config_rels]
                             if rel in new_contents]
        if prod_rels and model_oracle_rels:
            try:
                _restore_tests(tmp_path, new_contents, model_oracle_rels)
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": f"could not restore proposed tests: {exc}",
                        "provider": provider_used, "mode": mode,
                        "files": changed, "_hashes": content_hashes,
                        "_diff": diff_text, "_oracle": "model_tests"}
            checked = _checked()
            if checked[0] is None:
                return {"ok": False, "error": checked[1],
                        "provider": provider_used, "mode": mode, "_fatal": True}
            failures, via = checked
            if failures:
                noted = [
                    "model-touched tests failed (they are not the acceptance oracle):\n"
                    + item for item in failures
                ]
                return _rejected(noted, via, "model_tests")
            oracle_name = ("updated_tests" if "conflicting_tests" in evidence
                           else "pre_existing_tests" if verify.has_tests(root)
                           else "compile_lint") + "+model_tests_checked"
        elif test_rels:
            oracle_name = "test_edit_on_unchanged_code"
            edited = [rel for rel in test_rels if rel in new_contents
                      and (base_path / rel).is_file()]
            if provider_used != EXTERNAL and edited:
                try:
                    before = verify.run_tests(
                        base_path, sandbox_mod.suite_runner(base_path, sandbox))
                except (FileNotFoundError, RuntimeError, ValueError):
                    before = []  # no separate runner for this sandbox
                if before:
                    return _rejected(
                        ["the tests failed before this change and pass only because "
                         "they were edited; the code is unchanged:\n"
                         + "\n".join(edited)], via, "test_edit_hides_failure")
        elif verify.has_tests(root):
            oracle_name = "pre_existing_tests"
        else:
            oracle_name = "compile_lint"

        # Vacuous-suite gate: refuse --apply when no tests decide acceptance.
        test_count = _count_collected_tests(tmp_path)
        if (apply and prod_rels and oracle_name.startswith("compile_lint")
                and test_count == 0 and not allow_empty_oracle):
            return {"ok": False, "verified": True, "applied": False,
                    "error": "vacuous oracle: no pre-existing tests collected; "
                             "refuse --apply (pass --allow-empty-oracle to override)",
                    "files": changed, "provider": provider_used,
                    "provider_attempts": attempts, "usage": usage, "mode": mode,
                    "verified_via": via, "_hashes": content_hashes,
                    "_diff": diff_text, "_oracle": "vacuous_suite",
                    "_fatal": True}

        measured = None
        if coverage or min_coverage > 0:
            try:
                measured = _measure_coverage(
                    root, tmp_path, new_contents, sandbox,
                    tolerate_failures="known_failures" in evidence)
            except ValueError as exc:
                measured = {"percent": None, "error": str(exc)}
            evidence["changed_line_coverage"] = measured
            if min_coverage > 0 and ("error" in measured or (
                    measured["percent"] is not None
                    and measured["percent"] < min_coverage)):
                detail = measured.get("error") or (
                    f"tests executed {measured['executed']} of "
                    f"{measured['changed_lines']} changed lines "
                    f"({measured['percent']}%, need {min_coverage:g}%); not executed: "
                    + "; ".join(f"{rel}:{lines}" for rel, lines
                                in measured.get("missed", {}).items()))
                return _rejected([f"changed-line coverage: {detail}"], via,
                                 "changed_line_coverage")

        mutant_report = _mutant_probe(
            tmp_path, root, changed, graph, mutant_probe, sandbox, apply)

        staged: dict[str, bytes] = {}
        if apply:
            for rel in changed:
                src = contained_path(tmp_path, rel)
                if (src is None or not src.is_file()
                        or contained_path(root, rel) is None):
                    return {"ok": False, "verified": True, "applied": False,
                            "error": f"refusing to write outside the repo: {rel}",
                            "files": changed, "provider": provider_used,
                            "provider_attempts": attempts, "usage": usage,
                            "mode": mode}
                staged[rel] = tested[rel]
        hyp = store.record_hypothesis(
            root, task, changed, content_hashes, verified=True,
            attempts_used=attempt, diff=diff_text, oracle=oracle_name,
        )
        if apply:
            try:
                _commit_files(root, staged)
            except (OSError, ValueError) as exc:
                return {"ok": False, "verified": True, "applied": False,
                        "error": f"could not apply change: {exc}",
                        "files": changed, "hypothesis": hyp.id,
                        "provider": provider_used, "provider_attempts": attempts,
                        "usage": usage, "mode": mode}
            # Surgical reindex of changed paths after apply.
            live = graph_mod.load_graph(root) or graph_mod.index_repo(root)
            live, _ = graph_mod.reindex_dirty(live, root, changed)
            graph_mod.save_graph(live)
            _refresh_vectors(live)
        result = {"ok": True, "verified": True, "files": changed,
                  "hypothesis": hyp.id, "applied": apply, "oracle": oracle_name,
                  "provider": provider_used, "verified_via": via,
                  # Checking someone else's patch never calls a model.
                  "aux_summary": (None if provider_used == EXTERNAL else
                                  aux_mod.summarize_hypothesis(task, changed)),
                  "provider_attempts": attempts, "usage": usage, "mode": mode}
        result.update(evidence)
        if mutant_probe:
            result["mutant_probe"] = mutant_report
            if (mutant_report.get("probed", 0) > 0
                    and mutant_report.get("killed", 0) == 0):
                result["mutant_warning"] = (
                    "0 of N cheap AST mutants were killed by the suite")
        return result
