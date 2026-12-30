# Proofbraid: a local coding agent that verifies before it applies

Proofbraid is a local developer tool. It stops AI coding agents from breaking code during long tasks that touch many files.

License: MIT, see LICENSE.

## The idea in one paragraph

Proofbraid is a dependency graph plus verify before apply plus hypothesis
eviction. It maps a repo into a real dependency graph from the Python
parser, retrieves only the code that is structurally related to a task,
runs the existing tests to see which code the failing ones execute, and asks the Meta Model API (Muse Spark), or Baseten hosted Muse Spark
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
proofbraid propose <repo> "task" [--provider meta|baseten|custom] [--full] [--retry N] [--apply] [--sandbox local|bwrap|modal] [--mutant-probe N] [--min-coverage PCT] [--strict-tests] [--no-locate]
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
- `changed_line_coverage` says how many of the changed lines the tests
  executed, and which they missed. A passing suite proves nothing about
  lines it never ran. `--min-coverage 80` turns it into a gate. It costs a
  second test run; `--no-coverage` skips it.
- `removed_tests` and `weakened_tests` list existing tests that the change
  deletes, skips, or strips of assertions. They are reported, not failed,
  because a refactor can do this fairly. `--strict-tests` makes them fail.
- The test and lint configuration from before the change judges it, so
  deselecting a test in `pytest.ini` or `pyproject.toml` does not help. The
  change's own configuration is run second. `test_config_changed` names the
  files.
- `test_aware_code` lists new production code that could tell or fool a test
  run: it looks for pytest or unittest, patches them, calls `os._exit`, has an
  `__eq__` that is always true, or returns the literal a test expects for a
  literal input. It is a warning; `--strict-tests` rejects it.
- `new_dependencies` lists packages the change adds to the project's
  manifests, and whether each one is installed.
- Lint: only findings the change adds count, and only under rules the
  project configured. A project without a linter config is checked for
  syntax errors and undefined names alone. Autofix is always off.
- `conflicting_tests` means every failing test sits in a file the change
  also edits: an intended behaviour change, or a hidden break. That is a
  person's decision, so the check fails. After reading them,
  `--allow-test-updates` accepts, provided the edited tests pass.
- `--allow-known-failures` accepts failures that also happen without the
  change. It still rejects when any other test fails, or when the suite
  cannot finish. Do not use it to check a bug fix. Neither `--allow` flag is
  offered to agents over MCP.
- On a failed check, `baseline` says whether the code already failed
  before the change.
- `--patch` supports edits and new files. Deletions, renames, binaries and
  mode changes are rejected with a reason; `--base` handles deletions and
  renames of text files.

In GitHub Actions, check out with `fetch-depth: 0`, install the project's
own dependencies, then run
`proofbraid check . --base origin/main --min-coverage 80 --strict-tests`.

### New dependencies

Models invent package names, and an attacker can register an invented name.
A new third party import is therefore accepted only when:

- the project already declared the package before the change, or
- the change declares it **and** it is installed here, so the tests could
  really use it. Check that it is the package you want before installing it.

An import inside `try: ... except ImportError:` may be undeclared, but it must
be installed to be checked. Declarations are read from `pyproject.toml`
(PEP 621, PEP 735, Poetry, uv, PDM), `setup.cfg`, `setup.py`, `tox.ini`,
requirements files and inline script metadata (PEP 723). PyPI is never
queried: a name existing there does not make it safe.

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
   Code that the task names, or that a traceback in it points at, comes
   first.
2. It runs the current tests in a disposable copy. If some fail, the functions
   with lines that failing tests run, and passing tests mostly do not, are
   shown to the model too, with the test output (cut to 3000 characters). So "make the failing tests
   pass" is enough of a task. The `retrieval` report lists them under
   `suspects`. This costs one extra test run, stopped after 120 seconds, and
   sends the test output to the provider; `--no-locate` turns it off. It only
   chooses what the model sees and never decides acceptance.
3. It asks the chosen provider for a proposal. By default the model
   returns unified diffs, or SEARCH/REPLACE `edits` blocks. With `--full`
   it returns full new file contents as JSON instead.
4. It writes the proposal into a disposable temp copy of the repo. Diffs
   and SEARCH/REPLACE edits are applied in memory first with exact content
   match (indent-tolerant unique match for edits). Wrong `@@` line numbers
   are tolerated when the hunk context matches uniquely; ambiguous or
   non-matching context fails closed. A malformed proposal fails entirely,
   and nothing is partly applied. One that changes nothing is sent back
   without a test run.
5. It runs verification on the temp copy: `py_compile`, a linter when one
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
6. On a pass it saves the hypothesis, including the unified diff and which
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
proofbraid propose <repo> "make the failing tests pass" --retry 3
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

`PROOFBRAID_TIMEOUT` is optional: seconds to wait for a reply, 120 by default.
If a required one is missing, `propose` stops before any network call and names the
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
- `check_change(repo_path, patch? | base?, task?, min_coverage?, strict_tests?)`: verify a change the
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
- Fault location needs a failing test. It sees which lines ran, not why they
  went wrong, so a line that every test runs is hard to rank. On Python 3.10
  and 3.11 it sees only which functions ran and ranks less well. Code that runs
  only in a subprocess started by a test is not seen. It is off with
  `--sandbox modal`.
- Vectors are hashed TF-IDF (standard library, 256 dimensions), not
  neural embeddings.
- Hybrid retrieval is experimental. Use `proofbraid retrieve` and
  `proofbraid eval retrieve` to measure lexical vs hybrid and dependent
  recall on fixtures. Lexical retrieval is the proven fallback.
- Verification runs locally with a scrubbed child environment. Optional
  `--sandbox bwrap` fails closed when bubblewrap is missing. Modal remains
  unconfigured for live use.
- Two proposers are supported: Meta Model API (primary) and Baseten hosted Muse Spark Open (second).
- `--provider custom` was run live against NVIDIA NIM in December 2026 with
  small tasks. The meta and baseten presets and `proofbraid mcp` are covered by
  mocked tests only.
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
  imports in production files must resolve, or name a declared dependency.
- Changed-line coverage does not see code that runs only in a subprocess
  started by a test, and it counts lines the change's own tests execute.
  Executed is not the same as asserted; `--mutant-probe` helps there.
- Code under test runs in the same process as the test runner. A pass needs
  pytest's own finished report, not only exit code 0, but code written to
  forge that report would still get through. `test_aware_code` knows common
  patterns, not every possible one.
- A shared file such as `pyproject.toml` is put back whole for the first run.
  A change that edits its pytest settings and also needs another new setting
  there, such as a raised `requires-python`, can be rejected; split it in two.
- `weakened_tests` is a static count of assertions. It also flags tests that
  moved their assertions into a helper, and it misses a test whose expected value
  was changed, although such a test still cannot rescue a production change.
- Pytest plugins load only when the project declares them, so an unrelated
  plugin on the machine cannot change the result.
- On Python 3.10, reading `pyproject.toml` needs pip in the environment,
  because `tomllib` arrived in 3.11.
- Repos with a `src/` directory are tested with the copy's `src` first on
  `PYTHONPATH`, so an editable install cannot hide a broken change.
