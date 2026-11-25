# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Waves of hypotheses: propose several, score them all, keep only the best real gain.

Accepting a hypothesis as soon as one tests well commits the agent to changes
that later turn out to be noise: COA's SQL writer is not deterministic, so one
scoring of the same ontology varies by a question or two. In a wave the agent
proposes up to ``wave_size`` hypotheses, each a change to the same current
ontology. ``wave`` then scores the current ontology and every candidate on ALL
train questions. The best candidate is kept only when it answers more train
questions than the current ontology, and when a second, independent scoring of
the two agrees (best of several noisy scores beats the baseline by chance).

``propose``  Record the workspace ontology as the next candidate of this wave
             (checks citations and leaks first) and reset the workspace to the
             current ontology, so the next candidate starts from the same base.
``wave``     Score the wave and keep the winner, if any; every candidate is logged
             as a hypothesis with its score.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

WAVE_DIR = "wave"
STATE_FILE = "state.json"
CONFIG_KEY = "wave_size"
DEFAULT_WAVE_SIZE = 5
MAX_WAVE_SIZE = 10
# The scoring concurrency: a wave asks (wave_size + 3) x train questions.
WAVE_CONCURRENCY = 12


def wave_size(config: dict[str, Any]) -> int:
    """The job's hypotheses per wave, clamped to 1..MAX_WAVE_SIZE."""
    try:
        n = int(config.get(CONFIG_KEY) or DEFAULT_WAVE_SIZE)
    except (TypeError, ValueError):
        n = DEFAULT_WAVE_SIZE
    return max(1, min(MAX_WAVE_SIZE, n))


def _dir(harness: Path) -> Path:
    d = harness / WAVE_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def read_state(harness: Path) -> dict[str, Any]:
    """The wave in progress: its number and the candidates proposed so far."""
    path = harness / WAVE_DIR / STATE_FILE
    if not path.exists():
        return {"wave": 1, "candidates": []}
    return json.loads(path.read_text("utf-8"))


def _write_state(harness: Path, state: dict[str, Any]) -> None:
    (_dir(harness) / STATE_FILE).write_text(json.dumps(state, indent=2), encoding="utf-8")


def add_candidate(
    harness: Path, hypothesis: str, note: str, changed: list[str], ontology: str, r2rml: str
) -> tuple[int, dict[str, Any]]:
    """Store one candidate of the current wave; returns its slot and the new state."""
    state = read_state(harness)
    slot = len(state["candidates"]) + 1
    d = _dir(harness) / f"c{slot}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "ontology.ttl").write_text(ontology, encoding="utf-8")
    (d / "r2rml.ttl").write_text(r2rml, encoding="utf-8")
    state["candidates"].append({"slot": slot, "hypothesis": hypothesis, "note": note, "changed": changed})
    _write_state(harness, state)
    return slot, state


def candidate_files(harness: Path, slot: int) -> tuple[str, str]:
    """The ontology and R2RML of one candidate."""
    d = harness / WAVE_DIR / f"c{slot}"
    return (d / "ontology.ttl").read_text("utf-8"), (d / "r2rml.ttl").read_text("utf-8")


def next_wave(harness: Path) -> None:
    """Clear the finished wave's candidates and start the next one."""
    state = read_state(harness)
    for c in state["candidates"]:
        shutil.rmtree(harness / WAVE_DIR / f"c{c['slot']}", ignore_errors=True)
    _write_state(harness, {"wave": int(state["wave"]) + 1, "candidates": []})


def passed(results: dict[str, bool]) -> int:
    """How many questions passed."""
    return sum(1 for ok in results.values() if ok)


@dataclass
class Scored:
    """One candidate's scoring in a wave."""

    slot: int
    hypothesis: str
    score: int
    results: dict[str, bool]
    problems: list[str] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        """Passed every check (citations, leaks, validation)."""
        return not self.problems


@dataclass
class WaveDecision:
    """What a wave decided."""

    base_score: int
    winner: int | None  # slot of the kept candidate, if any
    best: int | None  # slot of the best valid candidate, kept or not
    confirm_score: int | None = None
    confirm_base_score: int | None = None

    def outcome(self, s: Scored) -> tuple[str, str]:
        """The candidate's outcome and why."""
        if not s.valid:
            return "invalid", "failed a check"
        if s.slot == self.winner:
            return "kept", (
                f"best of the wave: {s.score} vs {self.base_score} for the current ontology, "
                f"and {self.confirm_score} vs {self.confirm_base_score} when re-scored"
            )
        if s.slot == self.best:
            if s.score <= self.base_score:
                return "rolled back", f"best of the wave but no gain: {s.score} vs {self.base_score}"
            return "rolled back", (
                f"best of the wave ({s.score} vs {self.base_score}) but the gain did not hold up when re-scored "
                f"({self.confirm_score} vs {self.confirm_base_score})"
            )
        return "outranked", f"another hypothesis in the wave scored higher ({s.score})"


def choose(base_score: int, scored: list[Scored]) -> int | None:
    """The best valid candidate (earliest on a tie), or None when none is valid."""
    valid = [s for s in scored if s.valid]
    if not valid:
        return None
    return max(valid, key=lambda s: (s.score, -s.slot)).slot


def gained_lost(base: dict[str, bool], cand: dict[str, bool]) -> tuple[list[str], list[str]]:
    """Questions the candidate passes and the base fails, and the reverse."""
    gained = [q for q, ok in cand.items() if ok and not base.get(q)]
    lost = [q for q, ok in base.items() if ok and not cand.get(q)]
    return gained, lost
