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

import difflib
import hashlib
import re
import shutil
import sys
import tempfile
from pathlib import Path, PureWindowsPath

from . import aux_calls as aux_mod
from . import graph as graph_mod
from . import providers
from . import sandbox as sandbox_mod
from . import store, verify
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
PROMPT_FILE_CHAR_CAP = 24_000
PROMPT_MAP_CHAR_CAP = 4_000
PROMPT_BODY_FILE_LIMIT = 3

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
    "You are a precise coding assistant. You will receive a task, the "
    "structurally related symbols, and the current contents of their files. "
    "Rewrite ONLY the files that need to change. Reply with a single JSON "
    "object: {\"files\": [{\"path\": \"relative/path.py\", \"diff\": "
    "\"unified diff\"}]}. Each diff must contain exactly one --- a/path "
    "and +++ b/path header pair, followed by valid @@ hunk headers. "
    "Context and removed lines must match the current file exactly; "
    "@@ line numbers may be approximate. Use /dev/null only "
    "as the old path for a new file; do not delete files. Include no prose "
    "outside the JSON object."
)


def _parse_hunk_body(lines: list[str], start: int
                     ) -> tuple[list[tuple[str, str]], int, int, int]:
    """Parse hunk body lines. Returns (ops, next_index, old_count, new_count)."""
    ops: list[tuple[str, str]] = []
    pos = start
    seen_old = 0
    seen_new = 0
    while pos < len(lines) and not lines[pos].startswith("@@"):
        line = lines[pos]
        if line == "\\ No newline at end of file":
            pos += 1
            continue
        if not line or line[0] not in " +-":
            raise ValueError("malformed hunk line")
        marker, text = line[0], line[1:]
        ops.append((marker, text))
        if marker in " -":
            seen_old += 1
        if marker in " +":
            seen_new += 1
        pos += 1
    return ops, pos, seen_old, seen_new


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


def apply_unified_diff(original: str, diff: str) -> str:
    """Apply a unified diff with exact content match.

    @@ line numbers are used when they land on matching context; otherwise
    the hunk is anchored by unique exact content (no fuzzy matching).
    """
    if not isinstance(diff, str):
        raise ValueError("diff must be text")
    lines = diff.splitlines()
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

    source = original.splitlines()
    result: list[str] = []
    source_pos = 0
    line_pos = 2
    last_anchor = -1
    hunk_count = 0
    hunk_re = re.compile(
        r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
    while line_pos < len(lines):
        match = hunk_re.fullmatch(lines[line_pos])
        if not match:
            raise ValueError("malformed hunk header")
        old_start = int(match.group(1))
        old_count = int(match.group(2) or 1)
        new_count = int(match.group(4) or 1)
        if (old_start < (1 if old_count else 0)
                or int(match.group(3)) < (1 if new_count else 0)):
            raise ValueError("invalid hunk line position")

        ops, line_pos, seen_old, seen_new = _parse_hunk_body(lines, line_pos + 1)
        if seen_old != old_count or seen_new != new_count:
            raise ValueError("hunk line counts do not match the header")

        old_lines = [text for marker, text in ops if marker in " -"]
        hinted = None if old_count == 0 else old_start - 1
        if old_count == 0:
            hinted = old_start  # insertion after this many lines (0-based index)
        anchor = _find_hunk_anchor(source, old_lines, source_pos, hinted)
        if anchor < last_anchor:
            raise ValueError("hunks are not in ascending order")
        result.extend(source[source_pos:anchor])
        source_pos = anchor
        for marker, text in ops:
            if marker in " -":
                if source_pos >= len(source) or source[source_pos] != text:
                    reason = "context line" if marker == " " else "removed line"
                    raise ValueError(f"{reason} does not match the source")
                source_pos += 1
            if marker != "-":
                result.append(text)
        last_anchor = anchor
        hunk_count += 1

    if not hunk_count:
        raise ValueError("diff contains no hunks")
    result.extend(source[source_pos:])
    newline = "\r\n" if "\r\n" in original else (
        "\r" if "\r" in original and "\n" not in original else "\n")
    updated = newline.join(result)
    if original.endswith(("\n", "\r")):
        updated += newline
    return updated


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


def build_prompt(task: str, spans: list[graph_mod.Symbol], root: Path) -> str:
    """Task, budgeted signature map, and bodies for the top-ranked files.

    Full-file proposals have to return the whole file. A short snippet hides
    the tail, and the model then deletes code it was never shown. The map
    (Aider/CCE-style) puts signatures first under a char budget; only the
    top ``PROMPT_BODY_FILE_LIMIT`` files get full bodies so neighbors stay
    signature-only.
    """
    parts = [f"TASK: {task}\n", "REPO MAP (signatures, importance-ranked):"]
    files: list[str] = []
    map_chars = 0
    for sym in spans:
        sig = graph_mod.signature_line(root, sym)
        calls = f"  calls: {', '.join(sym.calls)}" if sym.calls else ""
        line = f"- {sym.file}:{sym.line}  {sig}{calls}"
        if map_chars and map_chars + len(line) + 1 > PROMPT_MAP_CHAR_CAP:
            parts.append(
                f"...[map truncated at {PROMPT_MAP_CHAR_CAP} characters; "
                "prefer the ranked files below]")
            break
        parts.append(line)
        map_chars += len(line) + 1
        if sym.file not in files:
            files.append(sym.file)
    body_files = files[:PROMPT_BODY_FILE_LIMIT]
    skipped = files[PROMPT_BODY_FILE_LIMIT:]
    parts.append(
        "\nCURRENT FILES (return a complete replacement, or a diff against these bytes):"
    )
    for rel in body_files:
        parts.append(f"\n--- {rel} ---\n{_file_for_prompt(root / rel)}")
    if skipped:
        parts.append(
            "\nSIGNATURE-ONLY (no body; edit only if the map is enough, "
            "else keep unchanged): " + ", ".join(skipped)
        )
    return "\n".join(parts)


def retrieve_for_task(root: Path, task: str,
                      graph: graph_mod.Graph | None = None) -> tuple[
        graph_mod.Graph, list[graph_mod.Symbol], dict]:
    """Index if needed, retrieve spans, and return a measurement report."""
    root = root.resolve()
    graph = graph or graph_mod.load_graph(root) or graph_mod.index_repo(root)
    stale = graph_mod.stale_files(graph, root)
    if stale:
        graph = graph_mod.index_repo(root)
        graph_mod.save_graph(graph)
        _refresh_vectors(graph)
    try:
        spans, report = vectors_mod.retrieve_hybrid_report(graph, task, root)
    except Exception:
        spans = graph_mod.retrieve_spans(graph, task)
        report = graph_mod.explain_retrieval(
            graph, task, spans, mode="lexical")
    spans = spans or graph.symbols[:12]
    if spans and report.get("total", 0) == 0:
        report = graph_mod.explain_retrieval(
            graph, task, spans, mode=report.get("mode", "lexical"))
    return graph, spans, report


def run_propose(root: Path, task: str, apply: bool = False,
                provider: str = "meta", sandbox: str = "local",
                diff: bool = True, retry: int = 1) -> dict:
    """Run one propose cycle with up to `retry` attempts (clamped to 1..5).

    Diff mode is the default (Agentless/Aider). Pass ``diff=False`` for
    full-file JSON. Returns a report dict; never raises for proposal
    failures — failures are reported, so the CLI can print them.
    """
    retry = max(1, min(int(retry), MAX_RETRY))
    root = root.resolve()
    graph, spans, retrieval = retrieve_for_task(root, task)
    prompt = build_prompt(task, spans, root)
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
                    build_retry_prompt(prompt, last_error, diff, graph))
            except providers.ProviderError as exc:
                report = {"ok": False, "error": str(exc), **base, "usage": usage}
                log.append({"attempt": number, "ok": False,
                            "error": str(exc)[:RETRY_ERROR_LIMIT]})
                continue
            usage = dict(providers.LAST_USAGE)
        files = proposal.get("files", []) if isinstance(proposal, dict) else []
        report = _attempt(root, task, files, diff, sandbox, apply,
                          {**base, "usage": usage}, number, graph)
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
                       graph: graph_mod.Graph) -> str:
    """Ask for a corrected proposal without resending the rejected JSON.

    The original prompt still carries the current files. The follow-up adds
    the symbol the verifier named, its callers and callees, and the verifier
    output. The rejected file body is not repeated.
    """
    kind = "unified diffs" if diff else "full file contents"
    context = graph_mod.failure_context(graph, error)
    return (
        f"{prompt}\n\nTHE PREVIOUS PROPOSAL FAILED VERIFICATION.\n"
        f"{context}\n\n"
        f"VERIFICATION OUTPUT:\n{error[:RETRY_ERROR_LIMIT]}\n\n"
        f"Fix the reported problem and return a corrected proposal as "
        f"{kind}, in exactly the same JSON format as before. Any diff must "
        f"apply to the ORIGINAL repository files shown above."
    )


DIFF_STORE_LIMIT = 100_000


def _unified_diff(root: Path, contents: dict[str, str]) -> str:
    """Unified diff of a proposal against the real repo, capped for storage."""
    chunks = []
    for rel in sorted(contents):
        src = contained_path(root, rel)
        old = ""
        if src is not None and src.is_file():
            old = src.read_text(encoding="utf-8", errors="replace")
        chunks.append("".join(difflib.unified_diff(
            old.splitlines(keepends=True),
            contents[rel].splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
        )))
    text = "".join(chunks)
    if len(text) <= DIFF_STORE_LIMIT:
        return text
    return text[:DIFF_STORE_LIMIT] + "\n...[diff truncated]\n"


def _content_hashes(contents: dict[str, str]) -> dict[str, str]:
    return {
        rel: hashlib.sha256(text.encode("utf-8")).hexdigest()
        for rel, text in contents.items()
    }


def _repo_has_tests(root: Path) -> bool:
    if (root / "tests").is_dir() or (root / "test").is_dir():
        return True
    for path in graph_mod.iter_python_files(root):
        if graph_mod.is_test_rel(path.relative_to(root).as_posix()):
            return True
    return False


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


def _restore_tests(tmp_path: Path, contents: dict[str, str], rels: list[str]) -> None:
    for rel in rels:
        if rel in contents:
            _write_inside(tmp_path, rel, contents[rel].encode("utf-8"))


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


def _attempt(root: Path, task: str, files, diff: bool, sandbox: str,
             apply: bool, base: dict, attempt: int,
             graph: graph_mod.Graph) -> dict:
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
        if graph_mod.is_hook_rel(rel) and not target.is_file():
            return {"ok": False,
                    "error": f"proposal adds protected file {rel!r}",
                    "provider": provider_used, "provider_attempts": attempts,
                    "usage": usage, "mode": mode}

    # Verify in a disposable copy, never the real repo.
    with tempfile.TemporaryDirectory(prefix="proofbraid-") as tmp:
        tmp_path = Path(tmp) / "repo"
        shutil.copytree(root, tmp_path, ignore=_copy_ignore)
        changed = []
        if diff:
            new_contents = {}
            for entry in files:
                rel = entry.get("path", "") if isinstance(entry, dict) else ""
                label = rel if isinstance(rel, str) and rel else "<unknown>"
                if not isinstance(entry, dict) or _real_path_blocked(root, rel):
                    return {"ok": False,
                            "error": f"malformed diff for {label}: unsafe file path",
                            "provider": provider_used, "provider_attempts": attempts,
                            "usage": usage, "mode": mode}
                if rel in new_contents:
                    return {"ok": False,
                            "error": f"malformed diff for {rel}: duplicate file entry",
                            "provider": provider_used, "provider_attempts": attempts,
                            "usage": usage, "mode": mode}
                diff_text = entry.get("diff")
                target = tmp_path / rel
                try:
                    original = target.read_bytes().decode("utf-8") if target.exists() else ""
                    new_contents[rel] = apply_unified_diff(original, diff_text)
                except (OSError, UnicodeError, ValueError) as exc:
                    return {"ok": False,
                            "error": f"malformed diff for {rel}: {exc}",
                            "provider": provider_used, "provider_attempts": attempts,
                            "usage": usage, "mode": mode}
            for rel, content in new_contents.items():
                try:
                    _write_inside(tmp_path, rel, content.encode("utf-8"))
                except (OSError, ValueError) as exc:
                    return {"ok": False,
                            "error": f"malformed diff for {rel}: {exc}",
                            "provider": provider_used, "provider_attempts": attempts,
                            "usage": usage, "mode": mode}
                changed.append(rel)
        else:
            new_contents = {}
            for entry in files:
                if not isinstance(entry, dict):
                    return {"ok": False,
                            "error": f"unsafe or empty file entry: {entry!r}",
                            "provider": provider_used, "mode": mode}
                rel = entry.get("path", "")
                content = entry.get("content")
                if not isinstance(content, str) or _real_path_blocked(root, rel):
                    shown = rel if isinstance(rel, str) else entry
                    return {"ok": False,
                            "error": f"unsafe or empty file entry: {shown!r}",
                            "provider": provider_used, "mode": mode}
                if rel in new_contents:
                    return {"ok": False,
                            "error": f"duplicate file entry: {rel!r}",
                            "provider": provider_used, "mode": mode}
                new_contents[rel] = content
            for rel, content in new_contents.items():
                try:
                    _write_inside(tmp_path, rel, content.encode("utf-8"))
                except (OSError, ValueError) as exc:
                    return {"ok": False,
                            "error": f"unsafe or empty file entry: {rel!r} ({exc})",
                            "provider": provider_used, "mode": mode}
                changed.append(rel)
        diff_text = _unified_diff(root, new_contents)
        content_hashes = _content_hashes(new_contents)
        unresolved = graph_mod.unresolved_references(root, graph, new_contents)
        if unresolved:
            return {"ok": False, "verified": False, "files": changed,
                    "failures": unresolved, "provider": provider_used,
                    "provider_attempts": attempts, "usage": usage,
                    "mode": mode, "_hashes": content_hashes,
                    "_diff": diff_text, "_oracle": "unresolved_references"}

        def _checked(sandbox_name: str):
            if sandbox_name == "modal":
                return sandbox_mod.verify_in_sandbox(tmp_path, lint_paths=changed)
            if sandbox_name == "local":
                return verify.verify_repo(tmp_path, lint_paths=changed), "local"
            return None

        def _rejected(failures: list[str], via: str, oracle_name: str) -> dict:
            return {"ok": False, "verified": False, "files": changed,
                    "failures": failures, "provider": provider_used,
                    "verified_via": via, "provider_attempts": attempts,
                    "usage": usage, "mode": mode, "_hashes": content_hashes,
                    "_diff": diff_text, "_oracle": oracle_name}

        test_rels = [rel for rel in changed if graph_mod.is_test_rel(rel)]
        prod_rels = [rel for rel in changed if rel not in test_rels]
        # Production edits are judged by the tests/hooks that already existed.
        # When any production file changes, every pre-existing oracle path is
        # reset (not only proposal-touched ones). Model-written tests are put
        # back only after that run passes, and cannot overrule the baseline.
        quarantine_rels = _oracle_quarantine_rels(root, changed, prod_rels)
        if prod_rels and quarantine_rels:
            _quarantine_tests(root, tmp_path, quarantine_rels)
        checked = _checked(sandbox)
        if checked is None:
            return {"ok": False, "error": f"unknown sandbox {sandbox!r}",
                    "provider": provider_used, "mode": mode, "_fatal": True}
        failures, via = checked
        if failures:
            oracle_name = ("test_edit_on_unchanged_code"
                           if test_rels and not prod_rels else "pre_existing_tests")
            if not test_rels and not _repo_has_tests(root):
                oracle_name = "compile_lint"
            return _rejected(failures, via, oracle_name)
        model_oracle_rels = [rel for rel in test_rels if rel in new_contents]
        if prod_rels and model_oracle_rels:
            try:
                _restore_tests(tmp_path, new_contents, model_oracle_rels)
            except (OSError, ValueError) as exc:
                return {"ok": False, "error": f"could not restore proposed tests: {exc}",
                        "provider": provider_used, "mode": mode,
                        "files": changed, "_hashes": content_hashes,
                        "_diff": diff_text, "_oracle": "model_tests"}
            checked = _checked(sandbox)
            if checked is None:
                return {"ok": False, "error": f"unknown sandbox {sandbox!r}",
                        "provider": provider_used, "mode": mode, "_fatal": True}
            failures, via = checked
            if failures:
                noted = [
                    "model-touched tests failed (they are not the acceptance oracle):\n"
                    + item for item in failures
                ]
                return _rejected(noted, via, "model_tests")
            oracle_name = ("pre_existing_tests" if _repo_has_tests(root)
                           else "compile_lint") + "+model_tests_checked"
        elif test_rels:
            oracle_name = "test_edit_on_unchanged_code"
        elif _repo_has_tests(root):
            oracle_name = "pre_existing_tests"
        else:
            oracle_name = "compile_lint"
        staged: list[tuple[Path, Path]] = []
        if apply:
            for rel in changed:
                src = contained_path(tmp_path, rel)
                dest = contained_path(root, rel)
                if src is None or dest is None or not src.is_file():
                    return {"ok": False, "verified": True, "applied": False,
                            "error": f"refusing to write outside the repo: {rel}",
                            "files": changed, "provider": provider_used,
                            "provider_attempts": attempts, "usage": usage,
                            "mode": mode}
                staged.append((src, dest))
        hyp = store.record_hypothesis(
            root, task, changed, content_hashes, verified=True,
            attempts_used=attempt, diff=diff_text, oracle=oracle_name,
        )
        if apply:
            try:
                staged_bytes = [(dest, src.read_bytes()) for src, dest in staged]
                for dest, _data in staged_bytes:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                for dest, data in staged_bytes:
                    dest.write_bytes(data)
            except OSError as exc:
                return {"ok": False, "verified": True, "applied": False,
                        "error": f"could not apply change: {exc}",
                        "files": changed, "hypothesis": hyp.id,
                        "provider": provider_used, "provider_attempts": attempts,
                        "usage": usage, "mode": mode}
            graph_mod.save_graph(graph_mod.index_repo(root))
            refreshed = graph_mod.load_graph(root)
            if refreshed is not None:
                _refresh_vectors(refreshed)
        return {"ok": True, "verified": True, "files": changed,
                "hypothesis": hyp.id, "applied": apply, "oracle": oracle_name,
                "provider": provider_used, "verified_via": via,
                "aux_summary": aux_mod.summarize_hypothesis(task, changed),
                "provider_attempts": attempts, "usage": usage, "mode": mode}
