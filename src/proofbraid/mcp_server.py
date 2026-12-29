"""Minimal MCP server: Proofbraid's verify before apply loop as tools.

Speaks JSON-RPC 2.0 over stdio, one JSON message per line. Only the
minimal MCP surface is implemented: ``initialize``, ``tools/list`` and
``tools/call``. Every tool calls the existing module functions directly.
Stdout carries JSON-RPC only; anything else printed goes to stderr.

Risk split: ``propose_change`` is dry-run only; ``apply_verified_change``
is the destructive apply path (one risk level per tool).
"""

from __future__ import annotations

import contextlib
import json
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__
from . import check as check_mod
from . import graph as graph_mod
from . import propose as propose_mod
from . import store, verify

PROTOCOL_VERSION = "2024-11-05"
GRAPH_LIMIT = 200


def _tool_error(message: str) -> tuple[dict, bool]:
    """Return a tool-level error payload (isError), not a protocol -32602."""
    return {"ok": False, "error": message}, True


def _repo(args: dict) -> Path | None:
    raw = args.get("repo_path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return Path(raw)


def _index_repository(args: dict) -> tuple[dict, bool]:
    repo = _repo(args)
    if repo is None:
        return _tool_error(
            "Missing required argument repo_path. "
            "Pass an absolute path to the git checkout.")
    graph = graph_mod.index_repo(repo)
    graph_mod.save_graph(graph)
    propose_mod._refresh_vectors(graph)
    return {"files_indexed": len(graph.files), "symbols": len(graph.symbols)}, False


def _get_graph(args: dict) -> tuple[dict, bool]:
    repo = _repo(args)
    if repo is None:
        return _tool_error(
            "Missing required argument repo_path. "
            "Pass an absolute path to the git checkout.")
    graph = graph_mod.load_graph(repo) or graph_mod.index_repo(repo)
    query = args.get("query")
    symbols = graph.symbols
    if isinstance(query, str) and query.strip():
        ranked = graph_mod.lexical_ranked(graph, query)
        symbols = ranked or symbols
    limit = GRAPH_LIMIT
    raw_limit = args.get("limit")
    if isinstance(raw_limit, int) and raw_limit > 0:
        limit = min(raw_limit, GRAPH_LIMIT)
    sliced = symbols[:limit]
    payload = {
        "symbols": [{"name": s.name, "kind": s.kind, "file": s.file,
                     "line": s.line, "calls": s.calls} for s in sliced],
        "total_symbols": len(graph.symbols),
        "returned": len(sliced),
        "has_more": len(symbols) > limit,
    }
    if payload["has_more"]:
        payload["note"] = (
            f"truncated to {limit} symbols; narrow with query= or raise limit"
        )
    return payload, False


def _verify_repo(args: dict) -> tuple[dict, bool]:
    repo = _repo(args)
    if repo is None:
        return _tool_error(
            "Missing required argument repo_path. "
            "Pass an absolute path to the git checkout.")
    failures = verify.verify_repo(repo)
    return {"ok": not failures, "result": "fail" if failures else "pass",
            "failures": failures}, bool(failures)


def _propose_change(args: dict) -> tuple[dict, bool]:
    """Dry-run propose only. ``apply`` is ignored with a warning."""
    repo = _repo(args)
    if repo is None:
        return _tool_error(
            "Missing required argument repo_path. "
            "Pass an absolute path to the git checkout.")
    task = args.get("task")
    if not isinstance(task, str) or not task.strip():
        return _tool_error(
            "Missing required argument task. Describe the change to propose.")
    try:
        retry = int(args.get("retry", 1))
    except (TypeError, ValueError):
        return _tool_error("retry must be an integer between 1 and 5.")
    if args.get("full") is True:
        diff = False
    elif "diff" in args:
        diff = args.get("diff") is True
    else:
        diff = True
    provider = args.get("provider") or "meta"
    if provider not in ("meta", "baseten", "fireworks", "custom", "all"):
        return _tool_error(
            f"Unknown provider {provider!r}. Use meta, baseten, fireworks, "
            "custom, or all.")
    report = propose_mod.run_propose(
        repo, task, apply=False, provider=provider, diff=diff, retry=retry,
    )
    if args.get("apply") is True:
        report = dict(report)
        report["apply_ignored"] = True
        report["warning"] = (
            "propose_change is dry-run only; call apply_verified_change with "
            "the hypothesis id after a verified pass."
        )
    failed = isinstance(report, dict) and report.get("ok") is False
    return report, failed


def _check_change(args: dict) -> tuple[dict, bool]:
    """Verify a patch or the working tree. Never writes repo files."""
    repo = _repo(args)
    if repo is None:
        return _tool_error(
            "Missing required argument repo_path. "
            "Pass an absolute path to the git checkout.")
    patch, base = args.get("patch"), args.get("base")
    if (patch is None) == (base is None):
        return _tool_error(
            "Pass exactly one of patch (a unified diff) or base (a git ref "
            "such as HEAD, to check edits already on disk).")
    minimum = args.get("min_coverage", 0)
    if (isinstance(minimum, bool) or not isinstance(minimum, (int, float))
            or not 0 <= minimum <= 100):
        return _tool_error("min_coverage must be a number from 0 to 100.")
    gates = {"min_coverage": minimum,
             "strict_tests": args.get("strict_tests") is True}
    # The flags that relax the gate are CLI-only: an agent must not be able
    # to excuse its own change.
    value = patch if base is None else base
    if not isinstance(value, str) or not value.strip():
        return _tool_error("patch and base must be non-empty strings.")
    if base is not None:
        report = check_mod.check_base(repo, base, **gates)
    else:
        task = args.get("task")
        report = check_mod.check_patch(
            repo, patch, task=task if isinstance(task, str) and task.strip()
            else "external patch", **gates)
    return report, report.get("ok") is False


def _apply_verified_change(args: dict) -> tuple[dict, bool]:
    repo = _repo(args)
    if repo is None:
        return _tool_error(
            "Missing required argument repo_path. "
            "Pass an absolute path to the git checkout.")
    hyp_id = args.get("hypothesis_id")
    if not isinstance(hyp_id, str) or not hyp_id.strip():
        return _tool_error(
            "Missing required argument hypothesis_id. "
            "Pass the id from a verified propose_change result.")
    report = propose_mod.apply_verified_hypothesis(repo, hyp_id.strip())
    return report, report.get("ok") is False


def _list_hypotheses(args: dict) -> tuple[dict, bool]:
    repo = _repo(args)
    if repo is None:
        return _tool_error(
            "Missing required argument repo_path. "
            "Pass an absolute path to the git checkout.")
    return {"hypotheses": [asdict(h) for h in store.load_hypotheses(repo)]}, False


def _schema(**props: dict) -> dict:
    required = [name for name, spec in props.items() if spec.pop("required", True)]
    return {"type": "object", "properties": props, "required": required}


_REPO = {"type": "string", "description": "path to the repository"}

# Annotations are additive hints for 2025-03-26+ clients; ignored by older ones.
_ANN_READ = {"readOnlyHint": True, "openWorldHint": False, "destructiveHint": False}
_ANN_INDEX = {"readOnlyHint": False, "destructiveHint": False,
              "idempotentHint": True, "openWorldHint": False}
_ANN_PROPOSE = {"readOnlyHint": False, "destructiveHint": False,
                "idempotentHint": False, "openWorldHint": False}
_ANN_APPLY = {"readOnlyHint": False, "destructiveHint": True,
              "idempotentHint": False, "openWorldHint": False}

TOOLS = {
    "index_repository": (
        _index_repository,
        "Index a Python repo into Proofbraid's dependency graph when the "
        "graph is stale. Returns files indexed and symbols found. Call "
        "before propose when files changed outside the daemon.",
        lambda: _schema(repo_path=dict(_REPO)),
        _ANN_INDEX,
    ),
    "get_graph": (
        _get_graph,
        "Search or list symbols and call edges. Prefer query= to narrow; "
        "default limit is small. Do not use this to propose edits.",
        lambda: _schema(
            repo_path=dict(_REPO),
            query={"type": "string", "required": False,
                   "description": "lexical filter over symbol names"},
            limit={"type": "integer", "required": False,
                   "description": f"max symbols to return (default/cap {GRAPH_LIMIT})"},
        ),
        _ANN_READ,
    ),
    "verify_repo": (
        _verify_repo,
        "Run verification (compile, lint when installed, tests) on the "
        "repo as-is. Read-only. Prefer propose_change for model edits.",
        lambda: _schema(repo_path=dict(_REPO)),
        _ANN_READ,
    ),
    "propose_change": (
        _propose_change,
        "Ask a model for a change and verify it in a disposable copy. "
        "Always dry-run: never writes the real repo. On success, read the "
        "hypothesis id and call apply_verified_change only if the user "
        "wants the change applied. Diff/SEARCH-REPLACE is the default; "
        "full=true opts into full file contents. If isError and failures "
        "list tests, fix those symbols and propose again.",
        lambda: _schema(
            repo_path=dict(_REPO),
            task={"type": "string", "description": "what to change"},
            provider={"type": "string", "required": False,
                      "enum": ["meta", "baseten", "fireworks", "custom", "all"],
                      "description": "same names as --provider, default meta"},
            diff={"type": "boolean", "required": False,
                  "description": "request unified diffs / edits (default true)"},
            full={"type": "boolean", "required": False,
                  "description": "request full file contents instead of diffs"},
            retry={"type": "integer", "required": False,
                   "description": "total attempts, 1 to 5 (default 1)"},
        ),
        _ANN_PROPOSE,
    ),
    "check_change": (
        _check_change,
        "Verify a change you wrote yourself; no model is called. Pass patch "
        "(a unified diff, not yet applied) to get a hypothesis id for "
        "apply_verified_change, or base (a git ref, e.g. HEAD) to check "
        "edits already on disk against that ref's original tests. Editing "
        "or deleting a failing test does not make the check pass. Read "
        "changed_line_coverage.missed for changed lines no test executed.",
        lambda: _schema(
            repo_path=dict(_REPO),
            patch={"type": "string", "required": False,
                   "description": "unified diff, as printed by git diff"},
            base={"type": "string", "required": False,
                  "description": "git ref to compare the working tree with"},
            task={"type": "string", "required": False,
                  "description": "short label stored with the hypothesis"},
            min_coverage={"type": "number", "required": False,
                          "description": "fail below this percent of changed "
                                         "lines executed by tests (default 0)"},
            strict_tests={"type": "boolean", "required": False,
                          "description": "fail if existing tests are removed, "
                                         "skipped or lose assertions"},
        ),
        _ANN_PROPOSE,
    ),
    "apply_verified_change": (
        _apply_verified_change,
        "Apply a previously verified hypothesis to the real repository. "
        "Destructive. Pass hypothesis_id from a successful propose_change "
        "or check_change. "
        "Never call this for exploration.",
        lambda: _schema(
            repo_path=dict(_REPO),
            hypothesis_id={"type": "string",
                           "description": "verified hypothesis id to apply"},
        ),
        _ANN_APPLY,
    ),
    "list_hypotheses": (
        _list_hypotheses,
        "Return the recorded hypotheses (verified and failed).",
        lambda: _schema(repo_path=dict(_REPO)),
        _ANN_READ,
    ),
}


def _error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": code, "message": message}}


def handle(message) -> dict | None:
    """Handle one decoded JSON-RPC message. Returns None for notifications."""
    if not isinstance(message, dict) or not isinstance(message.get("method"), str):
        return _error(message.get("id") if isinstance(message, dict) else None,
                      -32600, "invalid request")
    msg_id = message.get("id")
    if "id" not in message:
        return None  # notification, e.g. notifications/initialized
    method = message["method"]
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(msg_id, -32602, "params must be an object")
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "proofbraid", "version": __version__}}
    elif method == "tools/list":
        result = {"tools": [
            {"name": name, "description": desc, "inputSchema": schema(),
             "annotations": ann}
            for name, (_, desc, schema, ann) in TOOLS.items()]}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(name, str) or name not in TOOLS:
            return _error(msg_id, -32602, f"unknown tool {name!r}")
        # Bad / missing args become tool isError so the model can self-correct
        # (MCP 2025-11-25 guidance). Unknown tools stay protocol errors.
        if not isinstance(args, dict):
            output, failed = _tool_error("arguments must be an object")
        else:
            try:
                output, failed = TOOLS[name][0](args)
            except Exception as exc:  # report tool failures, never crash
                output, failed = {"error": f"{type(exc).__name__}: {exc}"}, True
        if isinstance(output, dict) and output.get("ok") is False:
            failed = True
        result = {"content": [{"type": "text", "text": json.dumps(output, indent=2)}],
                  "isError": failed}
    else:
        return _error(msg_id, -32601, f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def serve(stdin=None, stdout=None) -> None:
    """Read JSON-RPC lines from stdin and write responses to stdout."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            response = _error(None, -32700, f"parse error: {exc}")
        else:
            # Keep stray prints from tools off the protocol stream.
            with contextlib.redirect_stdout(sys.stderr):
                response = handle(message)
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()
