# Proofbraid: a local coding agent that verifies before it applies

Proofbraid is a local developer tool. It stops AI coding agents from breaking code during long tasks that touch many files.

License: MIT, see LICENSE.

## The idea in one paragraph

Proofbraid is a dependency graph plus verify before apply plus hypothesis
eviction. It maps a repo into a real dependency graph from the Python
parser, retrieves only the code that is structurally related to a task,
and asks the Meta Model API (Muse Spark), or Baseten hosted Muse Spark
Open as the open weights second proposer, to propose a change. Before
anything touches the real files, it checks that change in a disposable
copy of the repo: compile, lint and tests. Verified fixes are recorded as
hypotheses, and older hypotheses on the same files are evicted so stale
claims never linger. A dry run is the default. Nothing is applied without
a verified pass and an explicit `--apply` flag.

## Commands

```
proofbraid index <repo>                 parse repo -> .proofbraid/graph.json
proofbraid graph <repo>                 print symbols and call edges
proofbraid vectors <repo>               build local hybrid retrieval shards
proofbraid retrieve <repo> "task"       show retrieval seeds/neighbors (JSON)
proofbraid eval retrieve [--budget N]   offline Recall@N on frozen fixtures
proofbraid propose <repo> "task" [--provider meta|baseten|custom] [--full] [--retry N] [--apply] [--sandbox local|bwrap|modal] [--mutant-probe N]
proofbraid check <repo> --patch FILE|-   verify any agent's diff, no model call [--apply]
proofbraid check <repo> --base REF       verify everything changed since a git ref
proofbraid verify <repo>                run the verification loop directly
proofbraid hypotheses <repo>            list recorded hypotheses
proofbraid evictions <repo>             list superseded verified hypotheses
proofbraid providers                    show provider roles and config state
proofbraid daemon <repo> [--once]       surgical reindex on file change
proofbraid mcp                          run the MCP server on stdio
```

## Check a change from any agent

`proofbraid check` puts code written by Claude Code, Cursor, Codex or a
person through the same gate as `propose`. It calls no model and needs no
key. It exits 0 on a pass and 1 on a failure, and prints a JSON report.

```bash
git diff > change.patch
proofbraid check . --patch change.patch            # dry run, on a clean tree
proofbraid check . --patch change.patch --apply    # apply after a verified pass
proofbraid check . --base HEAD                     # the agent already edited files
proofbraid check . --base origin/main              # a whole branch, for CI
```

- `--base` compares the files on disk (committed, uncommitted and
  untracked) with the merge base of that ref. When production code changed,
  the tests from that commit decide, so editing or deleting a failing test
  does not help. It writes nothing to the repo.
- `removed_tests` lists tests the change deletes. It is a warning, not a
  failure: a change that only touches tests can still pass.
- On a failed check, `baseline` says whether the code already failed
  before the change.
- `--patch` supports edits and new files. Deletions, renames, binaries and
  mode changes are rejected with a reason; `--base` handles deletions and
  renames of text files.

In GitHub Actions, check out with `fetch-depth: 0`, install the project's
own dependencies, then run `proofbraid check . --base origin/main`.

## What `propose` does

1. It retrieves spans by fusing lexical matches with local vector
   similarity (RRF, k=60), expands reverse dependents then callees/callers,
   then ranks them by personalized importance on the call graph. Localization
   is hierarchical: ranked files → skeleton/signature map → ±N edit windows
   around top symbols (Agentless-style). Lexical retrieval is the proven
   fallback when no vectors exist. The propose report includes a `retrieval`
   object; `proofbraid retrieve` prints the same shape without calling a
   model. `proofbraid eval retrieve` scores patch localization and dependent
   recall on frozen fixtures (no network).
2. It asks the chosen provider for a proposal. By default the model
   returns unified diffs, or SEARCH/REPLACE `edits` blocks. With `--full`
   it returns full new file contents as JSON instead.
3. It writes the proposal into a disposable temp copy of the repo. Diffs
   and SEARCH/REPLACE edits are applied in memory first with exact content
   match (indent-tolerant unique match for edits). Wrong `@@` line numbers
   are tolerated when the hunk context matches uniquely; ambiguous or
   non-matching context fails closed. A malformed proposal fails entirely,
   and nothing is partly applied.
4. It runs verification on the temp copy: `py_compile`, a linter when one
   is installed, and pytest or unittest when tests exist. Optional
   `--sandbox bwrap` runs those steps under bubblewrap (fail-closed if
   `bwrap` is missing). Verify subprocesses get a scrubbed environment
   (no provider keys). The acceptance oracle is the repo's pre-existing
   tests and hooks: when any production file changes, every pre-existing
   test/hook path is reset for that run. Model-touched tests are checked
   afterwards and cannot be the reason a production change passes. `--apply`
   is refused when the oracle would be vacuous (no tests) unless
   `--allow-empty-oracle`. Optional `--mutant-probe N` records cheap AST
   mutant kills after a green run. New hook files are blocked.
5. On a pass it saves the hypothesis, including the unified diff and which
   oracle ran, appends superseded verified rows to
   `.proofbraid/evictions.json`, and applies the change only with
   `--apply`. On a failure it reports the reasons and leaves the real repo
   untouched.

The prompt packs a budgeted signature map, then ±N edit windows for the
top-ranked files (small files still get full bodies). Both modes reject
paths that leave the repo: absolute paths, `..`, backslashes, symlinks,
`.git`, and files the sandbox copy does not include (`.env`, virtualenvs,
`node_modules`, caches, `.git`). Writes do not follow symlinks. During
`propose`, the linter runs only on the changed Python files. The daemon
surgically re-indexes dirty files and rebuilds only their vector shards.
Live hypotheses are listed by `hypotheses`; superseded ones by `evictions`.

`--retry N` allows up to N total attempts (default 1, capped at 5). When
an attempt fails verification, the same provider is asked again. The
follow-up includes the original prompt, the symbol named by the failure
plus its callers and callees, symbol-scoped snippets around lint/traceback
locations, and the verifier output (cut to 4000 characters). It does not
resend the rejected file body. Every attempt is checked in its own fresh
temp copy, and `--apply` only fires after a verified pass.

```bash
proofbraid propose examples/sample_repo "fix the off by one in add()" --retry 3
proofbraid propose examples/sample_repo "fix add" --sandbox bwrap --mutant-probe 3
```

The code also accepts `--provider fireworks`, `--provider all` and
`--sandbox modal`. Modal is not configured for live use here.

## How to run

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/proofbraid index examples/sample_repo
.venv/bin/proofbraid graph examples/sample_repo
.venv/bin/proofbraid retrieve examples/sample_repo "fix the off by one in add()"
.venv/bin/proofbraid eval retrieve
.venv/bin/proofbraid verify examples/sample_repo
.venv/bin/proofbraid propose examples/sample_repo "fix the off by one in add()"
.venv/bin/proofbraid propose examples/sample_repo "fix the off by one in add()" --full
python -m unittest discover -s tests
```

There are no third party dependencies. It is pure Python 3.10+ standard
library, so the install is instant. Without the venv,
`PYTHONPATH=src python3 -m proofbraid ...` works too. Runtime data lives
in `.proofbraid` inside the target repo. The test suite mocks every model
call and needs no keys.

## Partner API: Meta Model API (Muse Spark), the primary proposer

This is the default provider for every `propose` call (see
`src/proofbraid/meta_client.py` and `src/proofbraid/providers.py`).

- Base URL: `https://api.meta.ai/v1`
- Auth: `Authorization: Bearer $MODEL_API_KEY`
- Endpoint: POST `/v1/chat/completions`
- Default model: `muse-spark-1.3`. Set `PROOFBRAID_MODEL` to use another
  model, such as `muse-spark-1.3-contributor`.
- Proven live on Oct 27: `propose` on the sample repo returned
  `ok: true` and `verified: true` and recorded a hypothesis, as a dry run.

```bash
export MODEL_API_KEY="..."
proofbraid propose examples/sample_repo "fix the off by one in add()"
proofbraid propose <repo> "task" --apply   # only after a verified pass
```

Without a key, `propose` fails cleanly with instructions instead of
pretending to work.

## Partner API: Baseten hosted Muse Spark Open, the second proposer

Baseten serves Meta open weights through the same chat completions shape.
It is the open weights second proposer, used with `--provider baseten`.

- Base URL: `https://inference.baseten.co/v1`
- Auth: `Authorization: Bearer $BASETEN_API_KEY`
- Model: exactly `meta-models/muse-spark-open-1026`
- Proven live: `propose --provider baseten` on the sample repo returned
  `ok: true` and `verified: true` and recorded a hypothesis, as a dry run,
  in both diff mode and `--full` mode.

```bash
export BASETEN_API_KEY="..." BASETEN_MODEL="meta-models/muse-spark-open-1026"
proofbraid propose examples/sample_repo "fix the off by one in add()" --provider baseten
```

Without a key, `propose --provider baseten` fails cleanly with
instructions.

## Works with any AI

The contract is simple: any model behind an OpenAI compatible chat
completions endpoint (POST `/chat/completions` with a Bearer key). The
meta, baseten and fireworks presets are conveniences, not the limit.
`--provider custom` reads three environment variables, all required:

- `PROOFBRAID_BASE_URL`: the API base, ending before `/chat/completions`
- `PROOFBRAID_API_KEY`: the key sent as the Bearer token
- `PROOFBRAID_MODEL`: the model name the endpoint expects

If one is missing, `propose` stops before any network call and names the
missing variable. `proofbraid providers` shows whether custom is ready.
Example with a local Ollama server (Ollama ignores the key, but one must
be set):

```bash
export PROOFBRAID_BASE_URL="http://localhost:11434/v1"
export PROOFBRAID_API_KEY="ollama"
export PROOFBRAID_MODEL="qwen2.5-coder"
proofbraid propose examples/sample_repo "fix the off by one in add()" --provider custom
```

Scope: OpenAI compatible shape only. There is no native Anthropic or
Gemini API support; use them only through an OpenAI compatible gateway.
Note that `PROOFBRAID_MODEL` is also the model override for the meta
preset.

## Use from any AI agent (MCP)

MCP (Model Context Protocol) is the open standard that lets AI agents call
outside tools. `proofbraid mcp` runs a stdio MCP server (JSON-RPC 2.0, one
message per line) that exposes seven tools with risk split:

- `index_repository(repo_path)`: index a repo, report files and symbols
- `get_graph(repo_path, query?, limit?)`: search/list symbols and call edges
- `verify_repo(repo_path)`: run verification, report pass or fail
- `propose_change(repo_path, task, provider, diff, full, retry)`: dry-run
  propose only (never writes the real repo). Diff/SEARCH-REPLACE default;
  `full: true` opts into full files. Missing args return tool `isError`
  messages the model can fix.
- `check_change(repo_path, patch? | base?, task?)`: verify a change the
  agent wrote itself, as a diff or as edits already on disk; no model call
- `apply_verified_change(repo_path, hypothesis_id)`: destructive apply of a
  previously verified hypothesis (separate tool, annotated destructive).
  Nothing is written unless every resulting file is byte for byte what was
  verified, and hypotheses accepted without any tests are refused. Changes
  to other files since verification are not detected
- `list_hypotheses(repo_path)`: the recorded hypotheses

Point an agent at it by using `proofbraid mcp` as the stdio command, for
example:

```json
{
  "mcpServers": {
    "proofbraid": {
      "command": "proofbraid",
      "args": ["mcp"],
      "env": {"MODEL_API_KEY": "your key here"}
    }
  }
}
```

Scope: the minimal MCP surface only (`initialize`, `tools/list`,
`tools/call`). No resources, prompts or sampling.

## Modal and Fireworks

Code paths for a Modal sandbox (`src/proofbraid/sandbox.py`) and Fireworks
summaries (`src/proofbraid/aux_calls.py`, `src/proofbraid/providers.py`) exist in
the repo. They are not configured or tested live. Verification runs locally, and the Fireworks summary is skipped when no key is set.

## Scope and honest limits

- The indexer covers Python only, using the standard library `ast`
  module. There is no tree-sitter and no JS or TS support.
- `propose` returns unified diffs (or SEARCH/REPLACE edits) by default.
  `--full` requests complete file contents. Diffs require exact context;
  `@@` line numbers may be wrong when the hunk still matches uniquely.
  There is no semantic fuzzy matching.
- Vectors are hashed TF-IDF (standard library, 256 dimensions), not
  neural embeddings.
- Hybrid retrieval is experimental. Use `proofbraid retrieve` and
  `proofbraid eval retrieve` to measure lexical vs hybrid and dependent
  recall on fixtures. Lexical retrieval is the proven fallback.
- Verification runs locally with a scrubbed child environment. Optional
  `--sandbox bwrap` fails closed when bubblewrap is missing. Modal remains
  unconfigured for live use.
- Two proposers are supported: Meta Model API (primary) and Baseten hosted Muse Spark Open (second).
- `--provider custom` and `proofbraid mcp` are covered by mocked tests only and have not been run live against a model or an agent.
- Indexed files carry provenance: a SHA-256 content hash, plus git HEAD
  and the last commit per file when the repo is a git repo.
- The daemon polls content hashes, which is simple and portable.
  It notices new Python files as well as edits and deletions.
- Symlinked files and directories are not indexed or edited.
- `propose` lints the files it would change. `verify` lints the repo.
- A production change is not accepted on the strength of a test the model
  added or edited. When production files change, every pre-existing
  test/hook path is reset for the acceptance run first. Test-only edits
  can land when they pass against the current code. New bare calls and
  imports in production files must resolve, so a change that adds a new
  third party dependency is rejected.
- Repos with a `src/` directory are tested with the copy's `src` first on
  `PYTHONPATH`, so an editable install cannot hide a broken change.
