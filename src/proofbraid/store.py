"""Hypothesis memory with eviction.

A hypothesis is one proposed change: the task, the files it touched, the
content hashes it was verified against, the unified diff, which oracle
accepted or rejected it, and whether verification passed.
The rule that makes this a *memory* instead of a log:

- When a hypothesis for a task verifies, every older hypothesis touching
  the same files is evicted (superseded). Stale, contradicted context is
  removed before it can be retrieved again — this is the eviction step
  from the hackathon proposal. Evicted rows are appended to
  ``.proofbraid/evictions.json`` so the audit trail survives.
- Failed hypotheses are kept (marked failed) so the agent does not retry
  the exact same change blindly, but they are never retrieved as context.

Stored as plain JSON under ``.proofbraid/hypotheses.json`` in the repo.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


@dataclass
class Hypothesis:
    id: str
    task: str
    files: list[str]
    hashes: dict[str, str]
    verified: bool
    failures: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    attempts_used: int = 1
    diff: str = ""
    oracle: str = ""


def hypotheses_path(root: Path) -> Path:
    return root.resolve() / ".proofbraid" / "hypotheses.json"


def evictions_path(root: Path) -> Path:
    return root.resolve() / ".proofbraid" / "evictions.json"


def load_hypotheses(root: Path) -> list[Hypothesis]:
    path = hypotheses_path(root)
    if not path.exists():
        return []
    known = {item.name for item in fields(Hypothesis)}
    loaded = []
    for raw in json.loads(path.read_text(encoding="utf-8")):
        loaded.append(Hypothesis(**{key: raw[key] for key in known if key in raw}))
    return loaded


def save_hypotheses(root: Path, hypotheses: list[Hypothesis]) -> None:
    path = hypotheses_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([asdict(h) for h in hypotheses], indent=2), encoding="utf-8"
    )


def load_evictions(root: Path) -> list[dict]:
    path = evictions_path(root)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def append_evictions(root: Path, entries: list[dict]) -> None:
    if not entries:
        return
    path = evictions_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_evictions(root)
    existing.extend(entries)
    path.write_text(json.dumps(existing, indent=2), encoding="utf-8")


def record_hypothesis(
    root: Path,
    task: str,
    files: list[str],
    hashes: dict[str, str],
    verified: bool,
    failures: list[str] | None = None,
    attempts_used: int = 1,
    diff: str = "",
    oracle: str = "",
) -> Hypothesis:
    """Save a hypothesis; on verified success, evict superseded ones."""
    hypotheses = load_hypotheses(root)
    hyp = Hypothesis(
        id=uuid.uuid4().hex[:8],
        task=task,
        files=sorted(files),
        hashes=hashes,
        verified=verified,
        failures=failures or [],
        attempts_used=attempts_used,
        diff=diff,
        oracle=oracle,
    )
    if verified:
        touched = set(files)
        kept: list[Hypothesis] = []
        evicted: list[dict] = []
        for old in hypotheses:
            if set(old.files) & touched and old.verified:
                entry = asdict(old)
                entry["superseded_by"] = hyp.id
                entry["evicted_at"] = time.time()
                evicted.append(entry)
            else:
                kept.append(old)
        hypotheses = kept
        append_evictions(root, evicted)
    hypotheses.append(hyp)
    save_hypotheses(root, hypotheses)
    return hyp
