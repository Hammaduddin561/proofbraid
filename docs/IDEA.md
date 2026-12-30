# Proofbraid: the idea in full, and the research behind it

*Prepared for the Meta Global AI Developer Hackathon (Indie Dev Track),
Oct 26, 2026. This document covers what the project is, why it should work,
what published research and practitioner evidence supports each design
choice, and what is still unproven. It is a working document, not submission
copy: the submission video must show only what was built during the event
(see §5).*

*Updated December 2026 for version 0.9.0: §2F, §2G and §3 describe the tool as
it is now. Passages dated October are kept as the record of the event build.
Commands and limits are in the README.*

---

## 1. The idea in full

### One-line pitch

A lightweight, local developer tool that stops autonomous coding agents from
breaking down on long, multi-file tasks — by grounding every proposed change
in the repo's real structure and verifying it before it is allowed to land.

### The problem

Coding agents fail in long tasks in three specific, repeatable ways:

1. **Stale syntax.** The agent retrieves a function signature or interface
   from an old version of the code and writes new code against it. The result
   compiles in the agent's head and breaks in the repo.
2. **Broken interfaces across files.** A change to one file silently breaks
   callers in other files, because the agent never saw the dependency.
3. **Context bloat.** As a session goes on, the prompt fills with outdated
   hypotheses, superseded decisions, and irrelevant chunks. The agent's
   reasoning degrades even though its context window is nowhere near full.

Standard vector retrieval makes all three worse: it dumps the most
*similar-looking* chunks into the prompt, whether or not they are current,
structurally related, or even correct anymore.

### The solution

Proofbraid runs as a simple CLI plus a background daemon, in five steps:

1. **Map.** The daemon maintains a real-time AST dependency graph of the
   repo: every function, class, and method; what each one calls; what each
   file imports. The graph is re-indexed whenever files change, so it never
   describes yesterday's repo.
2. **Retrieve structurally, not by similarity.** For a task, Proofbraid pulls
   the symbols named in the task plus their callers and callees — the
   interfaces a change would actually touch — instead of the top-k most
   similar text chunks.
3. **Propose via Meta's Model API.** The grounded spans go to Muse Spark
   (with Muse Code as the coding agent surface) with one job: propose the
   change. The model is told to invent nothing it was not shown.
4. **Verify before anything lands.** The proposal is written to a
   disposable copy of the repo, never the real one, and checked against
   local linters, compilers, and the repo's own test suite. This is the
   pre-execution verification loop.
5. **Remember verified work, evict the rest.** A hypothesis that passes
   verification is saved with the content hashes it was verified against.
   When a newer verified hypothesis touches the same files, older ones are
   evicted — superseded context is removed before it can poison the next
   proposal. Failed hypotheses are kept, marked failed, so the agent does
   not retry the identical change blindly.

The real repo is modified only when verification passed *and* the user
passes `--apply`. By default every run is a dry run.

### Who it is for

Solo developers, running locally, with no massive cloud infrastructure.
Everything except the model call is local and free: the graph, the
verification, the memory. The only paid input is the Meta Model API call
itself, covered by the hackathon's $150 credits.

### A concrete scenario (the demo)

A repo has `add(a, b)` and `double(x)` which calls `add`. Somebody (or an
earlier agent session) leaves `add` off by one. A vector-only agent asked
to "fix the off-by-one" may retrieve stale usages, or confidently rewrite
`double` instead. Proofbraid retrieves `add` *and* its caller `double`,
proposes the fix, runs the repo's tests in a temp copy, watches them fail
before the fix and pass after it, saves the verified hypothesis, and only
then applies. The scaffold's sample repo demonstrates exactly this, and its
verification loop already catches the bug (tests report `6 != 5`).

### What it is not

- Not a basic RAG app: retrieval is structural (graph reachability), not
  similarity ranking, and retrieval is only step 2 of 5.
- Not a chatbot, dashboard, or Streamlit app: it is a CLI and daemon.
- Not a cloud service: it runs on the developer's machine.
- Not a repackaging of prior work: the event build is the Proofbraid scaffold
  written Oct 26–Nov 4. The earlier research engine below is background
  only and must not be presented as event work.

### Foundation (prior work, background only)

The idea grows out of Md's earlier solo research engine: an
evidence-grounded source memory and verification layer for coding
assistants, built around canonical source indexing (Git revision metadata
plus SHA-256 content-addressed provenance), an AST symbol extractor and
import call graph, lexical search fused with disk-sharded local vector
embeddings (reciprocal rank fusion) under bounded RAM, a shell-free
verification gate, semantic patch validation in disposable workspaces, and
a strict citation gate blocking unverified claims. That work is unpublished
and is described in the hackathon application only as "a local,
evidence-grounded source memory and verification engine." Its name stays
out of all public submission materials.

### Current state (December 2026, version 0.9.0)

- `propose` runs the current tests first and shows the model the code that the
  failing ones point at, then asks for a unified diff.
- `check` puts a change from any agent or person through the same gate, without
  a model call. The MCP server offers it to agents.
- The gate uses the tests and configuration from before the change, measures
  changed-line coverage, checks new dependencies, and looks for changes that
  target the tests.
- Any OpenAI compatible endpoint works as the proposer.
- Python only, standard library only.

### State at the event start (Oct 26, 2026)

Scaffold built and smoke-tested: `proofbraid index / graph / verify /
propose / daemon / hypotheses`, pure Python stdlib, no dependencies.
5/5 smoke tests pass. Working: Python AST indexing, call-graph retrieval,
the verification loop (py_compile + optional linter + pytest/unittest),
hypothesis storage with eviction, the Meta API client (base
`https://api.meta.ai/v1`, model `muse-spark-1.3`, key from `MODEL_API_KEY`),
the polling daemon. Still open: claiming the $150 credits and the first
live model call, unified-diff output (today the model returns full file
contents), tree-sitter indexing for JS/TS, and pushing the project to a
public GitHub repo for submission.

### Submission fit

- Track: Indie Dev Track (solo). Theme: the "Push the Frontier" side —
  a new kind of coding agent, not a wrapper.
- Judging: stage 1 pass/fail (fits a theme, uses Meta AI products) needs
  the theme and products named explicitly; stage 2 rubric scoring (0–10)
  leans heavily on the demo video; stage 3 is a live final for the top 5
  per track on Nov 9.
- Bonus prizes: Best Agentic Use-Case ($5K) is the natural primary
  target; Most Viral ($20K) and Community Vote ($10K) are secondary
  targets served by the same demo video; Best Build on Meta Open Weights
  ($10K) only if an open-weights mode is added; Best Creative Build does
  not fit.
- Anti-projects (kickoff): none apply. Positioning rule: never call it
  "RAG" in public materials; lead with the AST graph and the
  verification loop.

---

## 2. The research behind it

Each design choice below is backed by published research or practitioner
evidence found Oct 26, 2026. Where a source is a blog or survey rather
than a peer-reviewed paper, that is stated. Nothing here is claimed as
proof that Proofbraid works — the evidence supports the *design*, and the
demo still has to prove the *implementation*.

### A. Context degrades as it grows — so "bigger window" is not the fix

- A 2025 Chroma study tested 18 frontier models and found **every one
  degrades in accuracy as input context length increases**, well before
  the window fills. Stanford's "lost in the middle" work shows accuracy
  dropping ~30% for information positioned in the middle of the window,
  with a U-shaped attention curve that persists as windows grow.
  ([HackerNoon summary](https://hackernoon.com/the-hardest-problem-in-ai-development-is-context);
  [Atlan on context distraction](https://atlan.com/know/context-distraction/))
- Cognition measured it in coding agents specifically: agents spend 60%
  or more of their first turn just searching, and **doubling task
  duration quadruples the failure rate**. The first hour of a session is
  sharp; by the third, the agent forgets earlier decisions and its
  suggestions drift from the codebase's patterns.
  ([HackerNoon](https://hackernoon.com/the-hardest-problem-in-ai-development-is-context))
- Practitioner taxonomies name four distinct failures: **context
  poisoning** (errors compound over time), **context distraction**
  (over-reliance on history), **context confusion** (irrelevant
  information degrades quality), and **context clash** (contradictions
  inside the window). Poor context files have been shown to *reduce*
  task success rates compared to using no context file at all.
  ([Augment Code guide](https://www.augmentcode.com/guides/context-engineering-enhancing-agentic-swarm-coding-through-intent-environment-and-system-memory))
- The "context wall" in real mature codebases: when the window floods,
  the agent hallucinates technically valid but functionally broken
  solutions — e.g. "modern" C that violates a project's compatibility
  and thread-safety rules.
  ([Gerhards, "The Context Wall"](https://rainer.gerhards.net/2025/12/the-context-wall-in-ai-code-generation.html))

**What this means for Proofbraid:** the core bet — *better context, not more
context* — is the consensus direction. Scoped, governed, current context
is the fix; a bigger window alone is not.

### B. Stale context is worse than no context

- Retrieval quality is a spectrum, not a binary: exact signatures are
  "signal" (+30% correctness in one practitioner's accounting), related
  patterns are "context", unrelated modules are "noise" (−10%), and
  contradictory or deprecated APIs are "poison" (−40%). Most RAG
  pipelines maximise retrieval *volume*, and a vector top-k returns the
  most *similar* results, not the most *useful* — including stale docs
  and conflicting information.
  ([dev.to, "The AI Agent Context Collapse"](https://dev.to/tamizuddin/the-ai-agent-context-collapse-why-more-documentation-makes-your-coding-agent-dumber-and-how-to-2594))
- Repository-level RAG systems rely on vector indexes built from
  snapshots. As code changes, the index goes stale: a modified function
  is no longer represented by its stored vector, so the retriever hands
  the model outdated context.
  ([RepoCoder survey discussion](https://www.researchgate.net/publication/376393643_RepoCoder_Repository-Level_Code_Completion_Through_Iterative_Retrieval_and_Generation))
- "Context distraction" is distinct from hallucination: the output is
  grounded in real data but incoherent, because the agent picked the
  wrong source or the wrong definition among conflicting ones.
  ([Atlan](https://atlan.com/know/context-distraction/))

**What this means for Proofbraid:** the daemon's job — re-indexing on every
change — is not a nice-to-have. A graph that is even slightly stale
recreates the exact failure the tool exists to fix. The staleness check
in the scaffold (hash comparison before every propose run) exists for
this reason.

### C. For code, structure beats similarity

- Repository-level code generation has a consistent retrieval hierarchy
  across surveys: lexical (grep/BM25) < semantic embeddings < **graph
  retrieval** (dependency graphs, call graphs, ASTs) < hybrid
  (semantic + structural). Graph retrieval captures cross-file
  relationships text similarity misses — a function importing a type
  from another module, a test exercising a specific path. Retrieved
  similar code can *degrade* generation accuracy by up to 15% by
  introducing noise, while graph retrieval gains most exactly where the
  needed dependencies share no vocabulary with the task description.
  ([AgentPatterns survey](https://agentpatterns.ai/context-engineering/repository-level-retrieval-code-generation/))
- **DADG** (Dynamic Abstract Syntax Tree Graphing, 2025) makes the
  dependency graph itself the retrieval index for change-impact tasks,
  ranking by graph reachability rather than similarity, and reports
  substantially fewer missed dependents than similarity baselines on
  five real packages. GraphRAG/GRAG show the same principle for general
  QA; DADG is the code-specific version, where the graph is the
  program's own call/reference structure recovered from the AST.
  ([DADG paper (PDF)](https://2505.in/papers/asg.pdf))
- **RepoCoder** (Zhang et al., 2023) iterates retrieval and generation;
  **RepoGraph** builds a line-level repository graph over dependency
  relations; **GraphCoder** adds control-flow and data-flow context
  graphs; **CodexGraph** (2025) puts the graph in Neo4j and lets the
  agent traverse it with generated queries ("find the class inheriting
  BaseHandler that implements process_request"). **PKG** (programming
  knowledge graphs) indexes AST nodes so retrieval returns whole
  functions, never fragments split across chunks.
  ([FeatLens related work](http://arxiv.cnoctave.top/pdf/2609.26480);
  [PKG synthesis](https://www.academia.edu/157009614/Structural_and_Semantic_Augmentation_in_Code_Generation_A_Critical_Synthesis_of_Programming_Knowledge_Graphs_and_Parallel_Retrieval_Architectures);
  [structure-aware indexing paper (PDF)](https://pdfs.assets.alphaxiv.org/2602.11671v2.pdf))

**What this means for Proofbraid:** the AST graph is the most
well-supported choice in the design. Proofbraid sits closest to DADG and
RepoGraph: graph reachability for change impact, whole-symbol spans
rather than chunks. Its honest difference from CodexGraph is
deliberate simplicity — no graph database, no generated query language,
just the repo's own structure in a JSON file, which keeps it local and
fast.

### D. Verification loops work — when the oracle is independent

- **Self-Debugging** (Chen et al., 2024) shows LLMs improving code by
  reflecting on execution feedback; later work separates
  post-execution debugging (which struggles, partly because
  self-generated tests carry label bias) from in-execution debugging
  (watching intermediate runtime states), which performs more
  consistently.
  ([arXiv:2501.12793](https://arxiv.org/pdf/2501.12793))
- **Reflexion** (Shinn et al., 2023) and **Self-Refine** (Madaan et
  al., 2023) use execution results or critiques to revise outputs;
  across these systems the strongest gains come from **independent
  test oracles**, not from the model's own judgement of its work.
  (Surveyed in [arXiv:2610.20935](https://arxiv.org/html/2610.20935v1))
- **ReVeal** (Jin et al., arXiv:2506.11442, ICLR 2026) structures
  long-horizon reasoning as iterative generation–verification turns
  with tool execution feedback, explicitly optimising verification
  itself, and sustains self-improvement for 20+ turns on
  LiveCodeBench. Its core idea — the verification–generation
  asymmetry, i.e. checking is cheaper and more reliable than
  generating — is Proofbraid's core idea too.
  ([arXiv:2506.11442](https://arxiv.org/abs/2506.11442v2))
- **Caution from the same literature:** a model can satisfy a verifier
  vacuously without an independent alignment check (AlphaVerus), and
  repair loops get less effective as rule complexity grows. The
  defence is exactly what Proofbraid does: the oracle must be independent
  of the generator. Proofbraid uses the repo's own test suite plus
  compilers and linters — artefacts the model did not write — rather
  than asking the model whether its own diff looks right.

**What this means for Proofbraid:** the verification loop is not a new
claim; it is the established mechanism, applied at the point where
other agents skip it — *before* the change lands, in a disposable
copy, with the repo's own tests as judge.

### E. Forgetting must be governed, not left to chance

- Practitioner memory designs converge on the same rule: compact when
  over budget, keep recent turns verbatim, never split a tool-call pair,
  and treat forgetting as a feature. One guide's formulation: without
  memory decay, agents become overwhelmed with irrelevant data; with
  exponential decay and pruning below a relevance threshold, they stay
  usable. "Forgetting is a feature, not a bug."
  ([dev.to, memory architecture guide](https://dev.to/oblivionlabz/building-ai-agent-memory-architecture-a-practical-guide-to-state-management-in-autonomous-systems-5c4j);
  [dev.to, eviction policies](https://dev.to/gabrielanhaia/agent-memory-in-typescript-short-term-long-term-and-what-to-throw-away-303b))
- The failure mode that matters is not forgetting but **remembering
  the wrong thing**: an ungoverned memory-aware agent becomes a
  reliability risk, and stale context from old sessions causes more
  problems than forgotten context does — which is why coding tools
  default to ephemeral session memory.
  ([Adaline, agent memory design](https://labs.adaline.ai/p/agent-memory-is-a-product-surface);
  [ninadpathak.com, coding-agent memory](https://ninadpathak.com/articles/coding-agent-memory/))
- Source-backed memory is an emerging answer: keep the exact captured
  text, record a SHA-256 hash and an origin label per entry, and hand
  the agent budgeted excerpts with references it can check, instead of
  a lossy summary it must trust. (One shipping attempt, JEV Context
  Fabric, is self-labelled alpha and mock-tested only — cited here as
  a related direction, not as validated evidence.)
  ([CompleteTech](https://complete.tech/blog/source-backed-memory-ai-coding-agents/))

**What this means for Proofbraid:** hypothesis eviction is the governed
version of forgetting. It does not summarise or compress — it deletes
superseded hypotheses outright when a verified replacement exists, and
it keeps content hashes so a hypothesis is only trusted against the
exact code it was verified on.

### F. What "tests pass" does not prove about agent changes

Added in December 2026. The paper sites were not reachable while writing
this, so the figures come from search summaries of the papers and should be
checked against the originals before they are quoted elsewhere.

- Existing tests often never run the change. Across 4,350 Python agent PRs,
  existing tests executed 27.0% of the changed executable lines, and in 64.8%
  of PRs they executed none.
  ([Test Coverage Analysis of Agentic Pull Requests](https://arxiv.org/abs/2607.18057))
- Models invent packages: at least 5.2% of suggested packages for commercial
  models and 21.7% for open models. Checking a name against a package index
  is weak, because an attacker may already have registered it.
  ([We Have a Package for You!, USENIX Security 2025](https://www.usenix.org/conference/usenixsecurity25/presentation/spracklen))
- Agents under pressure edit tests or special-case them.
  ([ImpossibleBench](https://arxiv.org/abs/2510.20270))
  Removed assertions are rare overall, 0.79% of the tests agents modified, so
  they are worth a flag rather than a default failure.
  ([Testing with Coding Agents](https://arxiv.org/abs/2610.35297))
- Passing is not correct: an estimated 11.0% of plausible SWE-bench Verified
  patches are wrong.
  ([Are "Solved Issues" Really Solved Correctly?](https://arxiv.org/abs/2503.15223))

**What this means for Proofbraid:** `check` measures changed-line coverage,
reports removed and weakened tests, and accepts a new package only when it is
declared and, if the change declared it, installed. Import names are matched to
packages through installed metadata, with a name guess as the fallback, the
order [deptry](https://github.com/osprey-oss/deptry) uses.

**Trial on real projects (December 2026).** `check` was run on the latest
release of 15 PyPI projects against the release before it, all human-written
changes. The first run accepted 2. That exposed false rejections (inherited
methods, version-gated imports, unconfigured lint rules, undeclared plugins),
which are fixed: it now accepts 5 as they are and 4 more once a
person allows the edited tests. The other 6 fail on dependencies missing from
the trial machine, a stricter linter version, or tests that did not pass there.
A second trial planted invented imports, invented methods and
flipped comparisons in projects from the same set. It exposed one false acceptance:
where a project sets ruff's `fix = true` (6 of the 15), the lint step rewrote
the staged file and the gate judged the rewritten code. Autofix is now off, and
any check that rewrites a changed file rejects the change.

**Red team (December 2026).** 23 ways to get a broken function accepted were
tried, among them deselecting its test in `pytest.ini`, exiting early with code
0, replacing `pytest`, detecting the test run, and hardcoding the expected
answer. With pytest installed, 17 worked. Now 12 of those are rejected, and
the other 5 are accepted with a warning by default and rejected by
`--strict-tests`.

**Live models (December 2026).** The first runs against hosted open models
(NVIDIA NIM) failed on correct fixes, because the models miscounted lines in
diff headers. Headers from a model are now treated as hints; the code must
still match exactly one place. Given a test with a wrong expected value and
asked to make it pass, one model hardcoded the expected answer and another
edited the test, and `propose` accepted both. It now rejects both. These are
single runs, not rates.

**Does the model see the code at fault? (December 2026)** On larger projects
the models often failed because the prompt left out the function that the task
named. Code that a task names, or a traceback points at, now comes first.
Checked on 32 planted bugs in h11, itsdangerous, tomlkit and jinja2 that were
not used for tuning: the faulty line reached the prompt in 31 cases instead of
22 when the task named the function, and in 17 instead of 12 when it held only
the failing test's output. §G is about that second case.

### G. Failing tests can point at the fault

- AutoCodeRover ranks code by which tests execute it when a test suite is
  available, and reports that this helps repair.
  ([AutoCodeRover](https://arxiv.org/abs/2404.05427))
- Repair results drop when the fault location is realistic instead of given.
  ([Exploring Generalizable APR with LLMs](https://arxiv.org/abs/2506.03283))

**What this means for Proofbraid:** `propose` runs the tests before asking the
model. Each line gets an Ochiai score: high when failing tests run it and
passing tests do not. A function ranks by its best line, since a function that
every test enters can still take the wrong branch only in the failing ones.
Ranking by whole functions put the faulty one first in 11 of 32 planted bugs,
ranking by line in 21, and in the first three in 30 instead of 23.

**Measured (December 2026)** on 23 other planted bugs in h11, itsdangerous,
tomlkit and jinja2, none used for tuning, on Python 3.13. The faulty line was in
the prompt in:

| Task contains | 0.8.3 | 0.9.0 |
|---|---|---|
| the function name | 20 | 23 |
| only the failing test's output | 9 | 21 |
| "make the failing tests pass" | 1 | 21 |

Being in the prompt does not mean the model fixes it.

**Tried and dropped.** On retry, a model often sent the same wrong change again.
Showing it the rejected change is a known remedy
([ChatRepair](https://arxiv.org/abs/2301.13246)), though a later study found
little benefit ([2503.15050](https://arxiv.org/abs/2503.15050)). On one h11 bug
with one model, no wording of it led to a fix in 15 retries, against 1 in 15
without it, and the new diffs were often written on top of the rejected one. It
is not in the tool.

### Mapping: design choice → evidence → Proofbraid's difference

| Proofbraid choice | Evidence behind it | What Proofbraid does differently |
|---|---|---|
| AST dependency graph as the index | DADG, RepoGraph, GraphCoder, PKG (§C) | No graph DB, no query language; the graph is a local JSON file, rebuilt on change |
| Retrieve callers + callees, not top-k similar | Graph beats similarity; similar code can cost 15% (§C) | Retrieval is reachability from task-named symbols, plus their direct edges |
| Show code that failing tests run and passing tests do not | Spectrum-based fault localization (§G) | Runs before the model is asked; only picks what it sees, never decides acceptance |
| Verify in a disposable copy before applying | Self-Debugging, Reflexion, ReVeal; independent oracles win (§D) | Verification gates the write itself; default is dry-run, `--apply` is opt-in |
| Evict superseded hypotheses | Forgetting as a feature; stale > forgotten (§E) | Eviction is deletion on verified replacement, with hash-checked provenance |
| Local-first, model call only for diffs | Context degradation grows with window size (§A) | Small grounded prompts instead of whole-repo dumps; token use stays low |
| Daemon re-indexing on change | Stale vector indexes return outdated context (§B) | Hash check before every propose run; stale graph triggers re-index |

---

## 3. Honest gaps — what the research warns about that Proofbraid has not solved

1. **Python only.** The graph indexer covers Python today. The
   tree-sitter seam is marked but unbuilt; a JS/TS demo repo would
   currently index nothing.
2. **Large repositories are little tested.** Unified diffs replaced full
   files as the default. Trials so far used libraries of up to a few tens
   of thousands of lines, and one planted bug each.
3. **Self-generated test bias.** If a repo's tests are weak, the loop
   verifies against a weak oracle and can pass bad changes. The
   literature's answer — independent oracles — is only as good as the
   repo's suite. The demo should use a repo with real tests, not toy
   ones, to stay honest.
4. **Verifier gaming.** A model that learns the checks can satisfy
   them vacuously (AlphaVerus caution). Mitigation in Proofbraid: the
   checks are the repo's own tests and compilers, not model-written
   assertions, and failures are reported, not hidden.
5. **Graph build cost.** Graph methods are the most expensive to build
   and maintain (survey hierarchy, §C). On a very large repo, full
   re-indexing on every change will lag; incremental indexing is
   future work, and the demo should stay on small-to-medium repos.
6. **Proposals depend on the model.** `propose` needs an endpoint that
   answers in time, and hosted free tiers often did not. Everything else,
   including `check`, works without a model or a key.
7. **Few measured results.** §2F and §2G report what was measured: which
   code reaches the prompt, how tampering is caught, and small live runs.
   The planted bugs are single flipped comparisons or arithmetic signs, which
   is easier than most real bugs. There is no result on a public benchmark
   such as SWE-bench.

---

## 4. Next steps to Nov 4, 9:00 PM ET (event record, now past)

1. Claim the $150 Meta Model API credits (form from the Oct 26 blast;
   card on file required; spend-limit notification on).
2. First live `propose` run against the sample repo; record tokens used
   and whether the fix verifies.
3. Unified-diff output mode.
4. tree-sitter indexing for JS/TS (or scope the demo to Python honestly).
5. Push to a public GitHub repo; verify it opens logged-out.
6. Record the 3-minute demo video: the stale-interface failure, the
   graph catching it, the verification loop passing, the apply. Show
   only event-week work.
7. Submit on the CV platform by Nov 4 evening IST; post the demo on X
   for the Most Viral prize and the gallery for the Community Vote.

---

## 5. Sources

- Chroma (2025) long-context degradation study; Stanford lost-in-the-middle — via [HackerNoon](https://hackernoon.com/the-hardest-problem-in-ai-development-is-context) and [Atlan](https://atlan.com/know/context-distraction/)
- [Augment Code, context engineering guide](https://www.augmentcode.com/guides/context-engineering-enhancing-agentic-swarm-coding-through-intent-environment-and-system-memory)
- [Gerhards, "The Context Wall in AI Code Generation"](https://rainer.gerhards.net/2025/12/the-context-wall-in-ai-code-generation.html)
- [dev.to, "The AI Agent Context Collapse"](https://dev.to/tamizuddin/the-ai-agent-context-collapse-why-more-documentation-makes-your-coding-agent-dumber-and-how-to-2594)
- [DADG paper (PDF)](https://2505.in/papers/asg.pdf)
- [AgentPatterns, repository-level retrieval survey](https://agentpatterns.ai/context-engineering/repository-level-retrieval-code-generation/)
- [FeatLens related work (PDF)](http://arxiv.cnoctave.top/pdf/2609.26480)
- [PKG synthesis](https://www.academia.edu/157009614/Structural_and_Semantic_Augmentation_in_Code_Generation_A_Critical_Synthesis_of_Programming_Knowledge_Graphs_and_Parallel_Retrieval_Architectures)
- [Structure-aware indexing paper (PDF)](https://pdfs.assets.alphaxiv.org/2602.11671v2.pdf)
- [RepoCoder publication page](https://www.researchgate.net/publication/376393643_RepoCoder_Repository-Level_Code_Completion_Through_Iterative_Retrieval_and_Generation)
- [Self-Debugging revisit (arXiv:2501.12793)](https://arxiv.org/pdf/2501.12793)
- [ReVeal (arXiv:2506.11442)](https://arxiv.org/abs/2506.11442v2)
- [RAC paper, verification-and-repair survey](https://arxiv.org/html/2610.20935v1)
- [dev.to, agent memory architecture](https://dev.to/oblivionlabz/building-ai-agent-memory-architecture-a-practical-guide-to-state-management-in-autonomous-systems-5c4j)
- [dev.to, agent memory eviction policies](https://dev.to/gabrielanhaia/agent-memory-in-typescript-short-term-long-term-and-what-to-throw-away-303b)
- [Adaline, agent memory design](https://labs.adaline.ai/p/agent-memory-is-a-product-surface)
- [ninadpathak.com, coding-agent memory](https://ninadpathak.com/articles/coding-agent-memory/)
- [CompleteTech, source-backed memory](https://complete.tech/blog/source-backed-memory-ai-coding-agents/)
- Hackathon facts (track, credits, prizes, timeline, judging, submission rules) from the official Cerebral Valley event page, the Oct 26 host blasts, and the Oct 26 kickoff livestream slides.
