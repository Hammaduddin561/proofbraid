"""Proofbraid CLI.

Usage:
    python3 -m proofbraid index <repo>
    python3 -m proofbraid graph <repo>
    python3 -m proofbraid verify <repo>
    python3 -m proofbraid check <repo> (--patch FILE | --base REF) [--apply]
    python3 -m proofbraid propose <repo> "task description" [--full] [--retry N] [--apply]
    python3 -m proofbraid retrieve <repo> "task description"
    python3 -m proofbraid eval retrieve [--budget N]
    python3 -m proofbraid daemon <repo> [--interval SECONDS] [--once]
    python3 -m proofbraid hypotheses <repo>
    python3 -m proofbraid evictions <repo>
    python3 -m proofbraid mcp
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from proofbraid import daemon as daemon_mod  # noqa: E402
from proofbraid import graph as graph_mod  # noqa: E402
from proofbraid import propose as propose_mod  # noqa: E402
from proofbraid import providers as providers_mod  # noqa: E402
from proofbraid import store  # noqa: E402
from proofbraid import verify as verify_mod  # noqa: E402


def _cmd_index(args) -> int:
    graph = graph_mod.index_repo(Path(args.repo))
    path = graph_mod.save_graph(graph)
    print(f"indexed {len(graph.files)} files, {len(graph.symbols)} symbols -> {path}")
    if graph.git_head:
        print(f"git HEAD: {graph.git_head[:12]}")
    try:
        from proofbraid import vectors as vectors_mod  # noqa: E402
        n_sym, n_files = vectors_mod.build_vectors(graph)
        print(f"vectors: {n_sym} symbols in {n_files} shards")
    except Exception as exc:
        print(f"vectors skipped: {exc}", file=sys.stderr)
    return 0


def _cmd_graph(args) -> int:
    graph = graph_mod.load_graph(Path(args.repo))
    if graph is None:
        print("no graph yet; run `proofbraid index` first", file=sys.stderr)
        return 1
    for sym in graph.symbols:
        print(f"{sym.kind:8} {sym.name}  {sym.file}:{sym.line}"
              f"  calls: {', '.join(sym.calls) or '-'}")
    return 0


def _cmd_verify(args) -> int:
    failures = verify_mod.verify_repo(Path(args.repo))
    if failures:
        print("VERIFICATION FAILED:")
        for failure in failures:
            print(f"---\n{failure}")
        return 1
    print("verified: no failures")
    return 0


def _cmd_propose(args) -> int:
    # Diff is the default. --full opts out; --diff remains for older scripts.
    diff = not getattr(args, "full", False)
    report = propose_mod.run_propose(
        Path(args.repo), args.task, apply=args.apply,
        provider=args.provider, sandbox=args.sandbox, diff=diff,
        retry=args.retry,
        mutant_probe=getattr(args, "mutant_probe", 0) or 0,
        allow_empty_oracle=getattr(args, "allow_empty_oracle", False),
        min_coverage=args.min_coverage, strict_tests=args.strict_tests,
        locate_fault=not args.no_locate,
    )
    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") else 1


def _percent(text: str) -> float:
    value = float(text)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("must be between 0 and 100")
    return value


def _add_gates(p: argparse.ArgumentParser) -> None:
    p.add_argument("--min-coverage", type=_percent, default=0, metavar="PCT",
                   help="fail unless tests execute at least PCT%% of the "
                        "changed lines")
    p.add_argument("--strict-tests", action="store_true",
                   help="fail when an existing test is removed, skipped, or "
                        "loses assertions")


def _cmd_check(args) -> int:
    from proofbraid import check as check_mod  # noqa: E402
    gates = {"coverage": not args.no_coverage,
             "min_coverage": args.min_coverage,
             "strict_tests": args.strict_tests,
             "allow_known_failures": args.allow_known_failures,
             "allow_test_updates": args.allow_test_updates}
    if args.base is not None:
        if args.apply:
            print("--apply needs --patch: --base checks files already on disk",
                  file=sys.stderr)
            return 2
        report = check_mod.check_base(
            Path(args.repo), args.base, sandbox=args.sandbox,
            mutant_probe=args.mutant_probe, **gates)
    else:
        try:
            data = (sys.stdin.buffer.read() if args.patch == "-"
                    else Path(args.patch).read_bytes())
            patch = data.decode("utf-8")
        except (OSError, UnicodeError) as exc:
            print(f"cannot read patch: {exc}", file=sys.stderr)
            return 2
        report = check_mod.check_patch(
            Path(args.repo), patch, task=args.task, apply=args.apply,
            sandbox=args.sandbox, mutant_probe=args.mutant_probe,
            allow_empty_oracle=args.allow_empty_oracle, **gates)
    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") else 1


def _cmd_retrieve(args) -> int:
    _graph, _spans, report = propose_mod.retrieve_for_task(
        Path(args.repo), args.task)
    print(json.dumps(report, indent=2))
    return 0


def _cmd_eval_retrieve(args) -> int:
    from proofbraid import eval_retrieve as eval_mod  # noqa: E402
    report = eval_mod.run_eval(budget=args.budget)
    print(json.dumps(report, indent=2))
    return 0


def _cmd_daemon(args) -> int:
    daemon_mod.watch(Path(args.repo), interval=args.interval, once=args.once)
    return 0


def _cmd_hypotheses(args) -> int:
    for hyp in store.load_hypotheses(Path(args.repo)):
        status = "verified" if hyp.verified else "FAILED"
        oracle = f" oracle={hyp.oracle}" if hyp.oracle else ""
        print(f"{hyp.id} [{status}] {hyp.task} :: {', '.join(hyp.files)}{oracle}")
    return 0


def _cmd_evictions(args) -> int:
    for entry in store.load_evictions(Path(args.repo)):
        hyp_id = entry.get("id", "?")
        task = entry.get("task", "")
        files = ", ".join(entry.get("files") or [])
        by = entry.get("superseded_by", "?")
        print(f"{hyp_id} [evicted by {by}] {task} :: {files}")
    return 0


def _cmd_providers(args) -> int:
    for row in providers_mod.provider_status():
        state = "ready" if row["ready"] else "not configured"
        print(f"{row['provider']:10} [{state}] {row['role']}")
        print(f"           key: {row['key_env']} "
              f"({'set' if row['key_set'] else 'missing'}); "
              f"model: {row['model']}")
        if row.get("base_url_env"):
            print(f"           base url: {row['base_url_env']} "
                  f"({'set' if row['base_url_set'] else 'missing'})")
    return 0


def _cmd_mcp(args) -> int:
    from proofbraid import mcp_server  # noqa: E402
    print("proofbraid MCP server listening on stdio", file=sys.stderr)
    mcp_server.serve()
    return 0


def _cmd_vectors(args) -> int:
    from proofbraid import vectors as vectors_mod  # noqa: E402
    graph = graph_mod.load_graph(Path(args.repo)) or graph_mod.index_repo(
        Path(args.repo))
    n_sym, n_files = vectors_mod.build_vectors(graph)
    print(f"vectors: {n_sym} symbols in {n_files} shards "
          f"(hashed TF-IDF, stdlib — not neural embeddings)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="proofbraid")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("index")
    p.add_argument("repo")
    p.set_defaults(func=_cmd_index)

    p = sub.add_parser("graph")
    p.add_argument("repo")
    p.set_defaults(func=_cmd_graph)

    p = sub.add_parser("verify")
    p.add_argument("repo")
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("propose")
    p.add_argument("repo")
    p.add_argument("task")
    p.add_argument("--diff", action="store_true",
                   help="request strict unified diffs (default; kept for "
                        "older scripts)")
    p.add_argument("--full", action="store_true",
                   help="request full file contents instead of unified diffs")
    p.add_argument("--retry", type=int, default=1, metavar="N",
                   help="total attempts (default 1, max 5); each failed "
                        "verification is fed back to the same provider")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--provider", default="meta",
                   choices=["meta", "baseten", "fireworks", "custom", "all"],
                   help="meta=primary, baseten=open-weights, "
                        "fireworks=aux-capable, custom=any OpenAI compatible "
                        "endpoint from PROOFBRAID_BASE_URL/API_KEY/MODEL, "
                        "all=cascade meta, baseten, fireworks")
    p.add_argument("--sandbox", default="local",
                   choices=["local", "bwrap", "modal"],
                   help="local (default), bwrap (fail-closed if missing), "
                        "or modal (fail-closed on --apply when unconfigured)")
    p.add_argument("--mutant-probe", type=int, default=0, metavar="N",
                   help="after a green verify, probe N cheap AST mutants "
                        "on changed production files (0=off)")
    p.add_argument("--allow-empty-oracle", action="store_true",
                   help="allow --apply when no pre-existing tests exist "
                        "(default: refuse vacuous compile_lint applies)")
    p.add_argument("--no-locate", action="store_true",
                   help="do not run the tests first to find which code the "
                        "failing ones execute")
    _add_gates(p)
    p.set_defaults(func=_cmd_propose)

    p = sub.add_parser("check",
                       help="verify a change written by any agent or person "
                            "(no model call, no key)")
    p.add_argument("repo")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--patch", metavar="FILE",
                        help="unified diff to verify; - reads stdin")
    source.add_argument("--base", metavar="REF",
                        help="verify everything changed since this git ref, "
                             "uncommitted work included, against its tests")
    p.add_argument("--task", default="external patch",
                   help="label stored with the hypothesis (--patch only)")
    p.add_argument("--apply", action="store_true",
                   help="apply the patch after a verified pass (--patch only)")
    p.add_argument("--sandbox", default="local", choices=["local", "bwrap"])
    p.add_argument("--mutant-probe", type=int, default=0, metavar="N")
    p.add_argument("--allow-empty-oracle", action="store_true",
                   help="allow --apply when no pre-existing tests exist")
    p.add_argument("--allow-known-failures", action="store_true",
                   help="accept test failures that already happen without the "
                        "change; do not use it to check a bug fix")
    p.add_argument("--allow-test-updates", action="store_true",
                   help="accept a behaviour change whose failing tests are all "
                        "in files the change edits; review conflicting_tests "
                        "first")
    p.add_argument("--no-coverage", action="store_true",
                   help="skip the second, traced test run that measures "
                        "changed-line coverage")
    _add_gates(p)
    p.set_defaults(func=_cmd_check)

    p = sub.add_parser("retrieve",
                       help="show which symbols a task would retrieve "
                            "(lexical or hybrid), for measurement")
    p.add_argument("repo")
    p.add_argument("task")
    p.set_defaults(func=_cmd_retrieve)

    p = sub.add_parser("eval", help="offline measurement harnesses")
    eval_sub = p.add_subparsers(dest="eval_command", required=True)
    pe = eval_sub.add_parser(
        "retrieve",
        help="score patch localization + dependent recall on frozen fixtures")
    pe.add_argument("--budget", type=int, default=8, metavar="N",
                    help="symbol budget for Recall@N (default 8)")
    pe.set_defaults(func=_cmd_eval_retrieve)

    p = sub.add_parser("daemon")
    p.add_argument("repo")
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--once", action="store_true")
    p.set_defaults(func=_cmd_daemon)

    p = sub.add_parser("hypotheses")
    p.add_argument("repo")
    p.set_defaults(func=_cmd_hypotheses)

    p = sub.add_parser("evictions",
                       help="list verified hypotheses superseded by a newer pass")
    p.add_argument("repo")
    p.set_defaults(func=_cmd_evictions)

    p = sub.add_parser("providers",
                       help="show each partner provider's role and config status")
    p.set_defaults(func=_cmd_providers)

    p = sub.add_parser("vectors",
                       help="build the hybrid-retrieval vector shards for a repo")
    p.add_argument("repo")
    p.set_defaults(func=_cmd_vectors)

    p = sub.add_parser("mcp",
                       help="run the MCP server (JSON-RPC over stdio)")
    p.set_defaults(func=_cmd_mcp)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
