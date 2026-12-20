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
proofbraid propose <repo> "task" [--provider meta|baseten|custom] [--full] [--retry N] [--apply]
proofbraid verify <repo>                run the verification loop directly
proofbraid hypotheses <repo>            list recorded hypotheses
proofbraid evictions <repo>             list superseded verified hypotheses
proofbraid providers                    show provider roles and config state
proofbraid daemon <repo> [--once]       reindex on file change
proofbraid mcp                          run the MCP server on stdio
```

What `propose` does:

1. It retrieves spans by fusing lexical matches with local vector
   similarity (RRF, k=60), expands reverse dependents then callees/callers,
   then ranks them by personalized importance on the call graph. Lexical
   retrieval is the proven fallback when no vectors exist. The propose
   report includes a `retrieval` object; `proofbraid retrieve` prints the
   same shape without calling a model. `proofbraid eval retrieve` scores
   patch localization and dependent recall on frozen fixtures (no network).
2. It asks the chosen provider for a proposal. By default the model
   returns one unified diff per file. With `--full` it returns full new
   file contents as JSON instead.
3. It writes the proposal into a disposable temp copy of the repo. In diff
   mode every diff is applied in memory first with exact content match.
   Wrong `@@` line numbers are tolerated when the hunk context matches
   uniquely; ambiguous or non-matching context fails closed. A malformed
   diff (bad header, bad hunk header, wrong line counts, unsafe path, or
   a file deletion) fails the whole proposal, and nothing is partly applied.
4. It runs verification on the temp copy: `py_compile`, a linter when one
   is installed, and pytest or unittest when tests exist. Verify
   subprocesses get a scrubbed environment (no provider keys). The
   acceptance oracle is the repo's pre-existing tests and hooks: when any
   production file changes, every pre-existing test/hook path is reset for
   that run (including `conftest.py` / `sitecustomize.py` / `*.pth`).
   Model-touched tests are checked afterwards and cannot be the reason a
   production change passes. A test-only proposal can still land when the
   new tests pass against the current code. A new bare call or import in a
   production file fails the attempt when it does not resolve to a builtin,
   a symbol in the graph, or a name defined in the proposal. New hook files
   are blocked.
5. On a pass it saves the hypothesis, including the unified diff and which
   oracle ran, appends superseded verified rows to
   `.proofbraid/evictions.json`, and applies the change only with
   `--apply`. On a failure it reports the reasons and leaves the real repo
   untouched.

The prompt starts with a budgeted signature map of the ranked symbols,
then full bodies for the top few files (neighbors stay signature-only),
each body capped at 24,000 characters. Both modes reject paths that leave
the repo: absolute paths, `..`, backslashes, symlinks, `.git`, and files
the sandbox copy does not include (`.env`, virtualenvs, `node_modules`,
caches, `.git`). Writes do not follow symlinks. During `propose`, the
linter runs only on the changed Python files, so lint debt elsewhere does
not block a fix. `proofbraid verify` still checks the whole repo. A new
Python file marks the graph stale, and the daemon rebuilds vector shards
when it re-indexes. Live hypotheses are listed by `hypotheses`; superseded
ones are listed by `evictions`.

`--retry N` allows up to N total attempts (default 1, capped at 5). When
an attempt fails verification, the same provider is asked again. The
follow-up includes the original prompt, the symbol named by the failure
plus its callers and callees, and the verifier output (cut to 4000
characters). It does not resend the rejected file body. The reply stays
in the same format (diffs by default, or full files with `--full`). Every
attempt is checked in its own fresh temp copy, and `--apply` only fires
after a verified pass. The result JSON adds `oracle`, `retrieval`,
`attempts_used`, and a per attempt `attempts` list. Retries are bounded;
there is no promise that the model converges on a fix.

```bash
proofbraid propose examples/sample_repo "fix the off by one in add()" --retry 3
```

The code also accepts `--provider fireworks`, `--provider all` and
`--sandbox modal`. These exist in code but are not configured.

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
message per line) that exposes five tools:

- `index_repository(repo_path)`: index a repo, report files and symbols
- `get_graph(repo_path)`: symbols and call edges, first 200 symbols
- `verify_repo(repo_path)`: run verification, report pass or fail
- `propose_change(repo_path, task, provider, apply, diff, full, retry)`:
  the propose flow, dry run by default, apply only after a verified pass.
  Diff mode is the default; set `full: true` or `diff: false` for full
  files. `retry` matches the CLI (default 1).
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
- `propose` returns unified diffs by default. `--full` requests complete
  file contents. Diffs require exact context; `@@` line numbers may be
  wrong when the hunk still matches uniquely. There is no fuzzy matching.
- Vectors are hashed TF-IDF (standard library, 256 dimensions), not
  neural embeddings.
- Hybrid retrieval is experimental. Use `proofbraid retrieve` and
  `proofbraid eval retrieve` to measure lexical vs hybrid and dependent
  recall on fixtures. Lexical retrieval is the proven fallback.
- Verification runs locally with a scrubbed child environment. There is
  no live sandbox.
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
  imports in production files must resolve.
