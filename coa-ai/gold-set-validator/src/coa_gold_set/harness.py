# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate via Gold Set: the harness around the agent.

1. Lays out a throw-away workspace (the proposal's ``ontology.ttl`` and
   ``r2rml.ttl``, the train questions with answers, ``TASK.md`` and a
   workspace-local agent) and, outside it, a harness directory the agent cannot
   write (train questions, target database, baseline findings, embedding cache).
2. Checks the input on every question, train and holdout: the "before" result.
3. Runs kiro-cli. After each session the harness does NOT trust the agent's
   report: it re-checks the candidate itself on every question, rejects it if it
   does not parse, adds validation errors, or leaks gold answers or questions, and
   resumes the same session with its own report (train questions only) until every
   train question passes or the budget runs out.
4. Writes the best accepted candidate (the updated ontology), a triple-level diff,
   and a report with train and holdout accuracy before and after.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from coa_common.constants import VOCAB_URI

from . import hypotheses as hyp
from . import kiro, waves
from .answers import format_expected, format_generated
from .checker import HARNESS_ENV, LEAK_QUESTIONS, render
from .diff import diff_turtle, find_leaks
from .evaluator import Evaluation, Evaluator, tier1_findings
from .executors import Target
from .gold_set import GoldSet
from .grounding import DOCS_DIR, Grounding, evaluate_grounding, read_schema
from .prompts import AGENT_RULES, DOCS_SECTION, FEEDBACK, STALL_NUDGE, TASK
from .sandbox import EmbeddingCache

MIN_SESSION_SECS = 120.0
# How a kiro-cli run ended, by exit code; any other non-zero code is "failed".
_SESSION_END = {0: "done", kiro.TIMED_OUT_RC: "timed_out", kiro.STALLED_RC: "stalled"}
DOC_SUFFIXES = {".md", ".txt", ".csv", ".json", ".yaml", ".yml", ".ttl", ".html", ".htm"}


@dataclass
class Budget:
    """How long the agent may work."""

    max_sessions: int = 4
    total_seconds: float = 3600.0
    idle_seconds: float = 600.0
    max_stall_resumes: int = 2


@dataclass
class Verdict:
    """The harness's own judgement of one candidate."""

    evaluation: Evaluation
    train_passed: list[str]
    holdout_passed: list[str]
    new_findings: list[str]
    leaks: list[str]
    leak_literals: list[str] = field(default_factory=list)
    grounding: Grounding = field(default_factory=Grounding)

    @property
    def clean(self) -> bool:
        """Parses, adds no validation errors, leaks nothing, and every edit is grounded and sourced."""
        return not self.evaluation.parse_error and not self.new_findings and not self.leaks and self.grounding.clean

    def summary(self, n_train: int) -> str:
        """One line for the agent."""
        if self.evaluation.parse_error:
            return f"rejected: {self.evaluation.parse_error}"
        parts = [f"{len(self.train_passed)}/{n_train} questions pass"]
        if self.new_findings:
            parts.append(f"{len(self.new_findings)} new validation error(s) — rejected")
        if self.leaks:
            parts.append(f"{len(self.leaks)} answer/question leak(s) — rejected")
            # The agent's own added text, so it can find and reword it; never the question or its id.
            shown = "; ".join(repr(lit[:120]) for lit in self.leak_literals[:3])
            parts.append(f"text that overlaps gold content: {shown}")
        if self.grounding.ungrounded:
            terms = ", ".join(repr(t) for t, _ in self.grounding.ungrounded[:5])
            parts.append(f"{len(self.grounding.ungrounded)} term(s) from outside knowledge — rejected: {terms}")
        if self.grounding.unsourced:
            subjects = ", ".join(s for s, _ in self.grounding.unsourced[:5])
            parts.append(
                f"{len(self.grounding.unsourced)} change(s) without a valid coa:evidence — rejected: {subjects}"
            )
        return "; ".join(parts)


@dataclass
class RunResult:
    """What the run produced."""

    out_dir: Path
    n_train: int
    before: Verdict
    after: Verdict
    sessions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def succeeded(self) -> bool:
        """Every train question passes with an accepted candidate."""
        return self.after.clean and len(self.after.train_passed) == self.n_train


class Harness:
    """Runs one Validate via Gold Set job."""

    def __init__(
        self,
        *,
        gold_set: GoldSet,
        target: Target,
        ontology_turtle: str,
        r2rml_turtle: str,
        out_dir: Path,
        budget: Budget | None = None,
        sql_model_id: str | None = None,
        kiro_model: str | None = None,
        cache_path: Path | None = None,
        docs_dir: Path | None = None,
        wave_size: int = waves.DEFAULT_WAVE_SIZE,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Bind the run's inputs; nothing is written until :meth:`run`.

        ``on_progress`` receives a snapshot after the input check and after every
        session: ``phase``, before/best train and holdout pass counts, and the
        sessions so far.
        """
        self.on_progress = on_progress
        self.docs_dir = docs_dir
        self.wave_size = max(1, min(waves.MAX_WAVE_SIZE, int(wave_size)))
        self.gold = gold_set
        self.target = target
        self.original = (ontology_turtle, r2rml_turtle)
        self.out = out_dir
        self.budget = budget or Budget()
        self.sql_model_id = sql_model_id
        self.kiro_model = kiro_model
        self.workspace = out_dir / "workspace"
        self.harness_dir = out_dir / "harness"
        self.cache = EmbeddingCache(cache_path or (self.harness_dir / "embeddings.jsonl"))
        self.evaluator = Evaluator(target, self.cache, model_id=sql_model_id)
        self.baseline_keys: set[str] = set()
        self.n_docs = 0

    # ── Layout ──────────────────────────────────────────────────────────

    def prepare(self) -> None:
        """Lay out the workspace and the harness directory."""
        for d in (self.workspace, self.harness_dir / "original"):
            d.mkdir(parents=True, exist_ok=True)
        onto, r2rml = self.original
        for name, text in (("ontology.ttl", onto), ("r2rml.ttl", r2rml)):
            (self.workspace / name).write_text(text, encoding="utf-8")
            (self.harness_dir / "original" / name).write_text(text, encoding="utf-8")
        train = [q.model_dump(mode="json") for q in self.gold.train]
        (self.harness_dir / "train.json").write_text(json.dumps(train, indent=2), encoding="utf-8")
        every = [q.model_dump(mode="json") for q in self.gold.questions]
        (self.harness_dir / LEAK_QUESTIONS).write_text(json.dumps(every, indent=2), encoding="utf-8")
        (self.harness_dir / "config.json").write_text(
            json.dumps(
                {
                    "target": self.target.model_dump(mode="json"),
                    "model_id": self.sql_model_id,
                    waves.CONFIG_KEY: self.wave_size,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        self.baseline_keys = {f.key for f in tier1_findings(onto)}
        (self.harness_dir / "baseline_findings.json").write_text(json.dumps(sorted(self.baseline_keys)), "utf-8")
        agent_view = [q.for_agent() for q in self.gold.train]
        (self.workspace / "gold_set.json").write_text(json.dumps(agent_view, indent=2), encoding="utf-8")
        self.n_docs = self._copy_docs()

    def _copy_docs(self) -> int:
        """Copy the reference documents (text files only) into ``workspace/docs``."""
        if self.docs_dir is None:
            return 0
        target = self.workspace / "docs"
        target.mkdir(exist_ok=True)
        count = 0
        for path in sorted(self.docs_dir.rglob("*")):
            if path.is_file() and not path.is_symlink() and path.suffix.lower() in DOC_SUFFIXES:
                for root in (target, self.harness_dir / DOCS_DIR):
                    # The harness keeps its own copy: the agent can write workspace/docs,
                    # so citations are checked against what it was given, not what it edited.
                    dest = root / path.relative_to(self.docs_dir)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, dest)
                count += 1
        return count

    # ── Verification ────────────────────────────────────────────────────

    def verify(self, ontology_turtle: str, r2rml_turtle: str) -> Verdict:
        """Check a candidate on every question, as the harness (not the agent) sees it."""
        ev = self.evaluator.evaluate(ontology_turtle, r2rml_turtle, self.gold.questions)
        if ev.parse_error:
            return Verdict(ev, [], [], [], [])
        holdout_ids = {q.id for q in self.gold.holdout}
        passed = set(ev.passed)
        new = [f.key for f in ev.findings if f.key not in self.baseline_keys]
        onto, r2rml = self.original
        added = diff_turtle(onto, ontology_turtle).added_literals + diff_turtle(r2rml, r2rml_turtle).added_literals
        found = find_leaks(added, self.gold.questions, self._known_text())
        leaks = [f"{lk.qid}:{lk.kind}:{lk.value}" for lk in found]
        leak_literals = list(dict.fromkeys(lk.literal for lk in found))
        grounding = evaluate_grounding(
            self.harness_dir,
            onto,
            r2rml,
            ontology_turtle,
            added,
            [q.question for q in self.gold.train],
            {q.id for q in self.gold.train},
        )
        return Verdict(
            ev,
            train_passed=sorted(passed - holdout_ids),
            holdout_passed=sorted(passed & holdout_ids),
            new_findings=new,
            leaks=leaks,
            leak_literals=leak_literals,
            grounding=grounding,
        )

    def _known_text(self) -> str:
        """Everything the agent was given to read: the documents and the original ontology's literals."""
        texts = [self.original[0], self.original[1]]
        if self.docs_dir is not None:
            for path in sorted(self.docs_dir.rglob("*")):
                if path.is_file() and not path.is_symlink() and path.suffix.lower() in DOC_SUFFIXES:
                    texts.append(path.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(texts)

    def _train_report(self, verdict: Verdict, onto: str, r2rml: str) -> str:
        """The checker-style report, restricted to train questions."""
        train_ids = {q.id for q in self.gold.train}
        ev = verdict.evaluation
        train_only = Evaluation(
            results=[r for r in ev.results if r.qid in train_ids],
            findings=ev.findings,
            mapped_classes=ev.mapped_classes,
            parse_error=ev.parse_error,
        )
        return render(train_only, self.baseline_keys, self.harness_dir, onto, r2rml, self.gold.train)

    # ── The loop ────────────────────────────────────────────────────────

    def run(self) -> RunResult:
        """Prepare, check the input, let the agent work, write the outputs."""
        self.prepare()
        onto, r2rml = self.original
        n_train = len(self.gold.train)
        self._progress("checking the input ontology")
        before = self.verify(onto, r2rml)
        self.before = before
        train_ids = {q.id for q in self.gold.train}
        hyp.init_accepted(
            self.harness_dir,
            onto,
            r2rml,
            {r.qid: {"passed": r.passed, "sql": r.sql} for r in before.evaluation.results if r.qid in train_ids},
        )
        self._progress("indexing the data for find")
        self._build_value_index()
        _log(f"before: {before.summary(n_train)}; holdout {len(before.holdout_passed)}/{len(self.gold.holdout)}")
        best: tuple[Verdict, str, str] = (before, onto, r2rml)
        sessions: list[dict[str, Any]] = []
        self._progress("agent working", best=before, sessions=sessions)

        if len(before.train_passed) < n_train:
            checker_cmd = kiro.checker_command(sys.executable)
            (self.workspace / "TASK.md").write_text(
                TASK.format(
                    n_train=n_train,
                    n_passing=len(before.train_passed),
                    dialect=self.target.dialect,
                    checker_cmd=checker_cmd,
                    vocab_uri=VOCAB_URI,
                    docs_section=DOCS_SECTION.format(n_docs=self.n_docs) if self.n_docs else "",
                    wave_size=self.wave_size,
                ),
                encoding="utf-8",
            )
            kiro.write_agent(self.workspace, checker_cmd, AGENT_RULES.format(checker_cmd=checker_cmd))
            best, sessions = self._agent_loop(best, n_train)

        verdict, fixed_onto, fixed_r2rml = best
        result = RunResult(self.out, n_train, before, verdict, sessions)
        self._write_outputs(result, fixed_onto, fixed_r2rml)
        return result

    def _build_value_index(self) -> None:
        """Build find's value index before the agent starts, so its first find does not wait for it."""
        started = time.monotonic()
        try:
            with (self.harness_dir / "checker.log").open("a", encoding="utf-8") as log, contextlib.redirect_stdout(log):
                hyp.load_value_index(self.harness_dir, self.target, read_schema(self.original[1]))
            _log(f"value index built in {time.monotonic() - started:.0f}s")
        except Exception as e:  # noqa: BLE001 — find then builds it on first use and reports any error
            _log(f"value index not built ({type(e).__name__}: {str(e)[:200]})")

    def _progress(self, phase: str, *, best: Verdict | None = None, sessions: list | None = None) -> None:
        """Report a progress snapshot (best effort: a failing callback never stops the run)."""
        if self.on_progress is None:
            return
        before = getattr(self, "before", None)
        snapshot = {
            "phase": phase,
            "train_count": len(self.gold.train),
            "holdout_count": len(self.gold.holdout),
            "train_passed_before": len(before.train_passed) if before else None,
            "holdout_passed_before": len(before.holdout_passed) if before else None,
            "train_passed_after": len(best.train_passed) if best else None,
            "holdout_passed_after": len(best.holdout_passed) if best else None,
            "sessions": list(sessions or []),
        }
        try:
            self.on_progress(snapshot)
        except Exception as e:  # noqa: BLE001
            _log(f"progress callback failed: {type(e).__name__}")

    def _agent_loop(self, best: tuple[Verdict, str, str], n_train: int):  # noqa: ANN202
        env = dict(os.environ)
        env[HARNESS_ENV] = str(self.harness_dir.resolve())
        if env.get("KIRO_API_KEY"):
            # Headless (API key): give the run its own HOME, so concurrent runs never
            # share kiro-cli's session store and --resume finds this run's conversation.
            home = self.out / "kiro-home"
            home.mkdir(parents=True, exist_ok=True)
            env["HOME"] = str(home)
        deadline = time.monotonic() + self.budget.total_seconds
        message = "Complete the task described in TASK.md in this directory."
        sessions: list[dict[str, Any]] = []
        attempt = stalls = 0
        # Why each run starts: the first one, a resume with the harness's feedback,
        # or a resume nudging a run that went silent.
        run_kind = "start"
        transcript = self.harness_dir / "transcript.log"
        while attempt < self.budget.max_sessions:
            remaining = deadline - time.monotonic()
            if sessions and remaining < MIN_SESSION_SECS:
                _log(f"{remaining:.0f}s left, not starting another session")
                break
            started = time.monotonic()
            resume = bool(sessions)  # before this run's row is added
            # A row per kiro-cli run, reported when it starts and updated as it ends.
            row: dict[str, Any] = {
                "session": len(sessions) + 1,
                "kind": run_kind,
                "status": "running",
                "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            sessions.append(row)
            hyp.set_session(self.harness_dir, row["session"])
            self._progress("agent working", best=best[0], sessions=sessions)
            credits = [0.0]
            rc = kiro.run_session(
                self.workspace,
                message,
                resume=resume,
                timeout=max(remaining, 1.0),
                idle_timeout=self.budget.idle_seconds,
                transcript=transcript,
                env=env,
                model=self.kiro_model,
                credits=credits,
            )
            # Whole thousandths of a credit: the job row holds integers, not floats.
            row.update(
                status="checking",
                rc=rc,
                seconds=round(time.monotonic() - started),
                millicredits=round(credits[0] * 1000),
            )
            self._progress("checking the agent's changes", best=best[0], sessions=sessions)
            # Only what `try` kept counts: an edit the agent never tested is not a result.
            onto, r2rml = hyp.accepted(self.harness_dir)
            verdict = self.verify(onto, r2rml)
            summary = verdict.summary(n_train)
            row.update(
                status=_SESSION_END.get(rc, "done" if rc == 0 else "failed"),
                summary=summary,
                train_passed=verdict.train_passed,
                holdout_passed=verdict.holdout_passed,
            )
            _log(f"session {len(sessions)} rc={rc}: {summary}; holdout {len(verdict.holdout_passed)}")
            # The result is the kept state itself. Waves only keep a confirmed gain, so
            # it is the best ontology; picking the highest of several noisy session
            # scores instead would favour a lucky scoring of the same ontology.
            if verdict.clean and onto != best[1]:
                best = (verdict, onto, r2rml)
            self._progress("agent working", best=best[0], sessions=sessions)
            if verdict.clean and len(verdict.train_passed) == n_train:
                break
            if rc == kiro.STALLED_RC and stalls < self.budget.max_stall_resumes:
                stalls += 1
                message = STALL_NUDGE.format(idle_minutes=round(self.budget.idle_seconds / 60), summary=summary)
                run_kind = "nudge"
                continue
            attempt += 1
            message = FEEDBACK.format(summary=summary, report=self._train_report(verdict, onto, r2rml))
            run_kind = "feedback"
        return best, sessions

    # ── Outputs ─────────────────────────────────────────────────────────

    def _write_outputs(self, result: RunResult, onto: str, r2rml: str) -> None:
        fixed = self.out / "fixed"
        fixed.mkdir(parents=True, exist_ok=True)
        (fixed / "ontology.ttl").write_text(onto, encoding="utf-8")
        (fixed / "r2rml.ttl").write_text(r2rml, encoding="utf-8")
        o_onto, o_r2rml = self.original
        diffs = {"ontology": diff_turtle(o_onto, onto), "r2rml": diff_turtle(o_r2rml, r2rml)}
        for name, d in diffs.items():
            (fixed / f"{name}.diff").write_text(
                "".join(f"- {t}\n" for t in d.removed) + "".join(f"+ {t}\n" for t in d.added), encoding="utf-8"
            )
        log = hyp.read_log(self.harness_dir)
        report = {
            "gold_set": self.gold.name,
            "train": len(self.gold.train),
            "holdout": len(self.gold.holdout),
            "before": _verdict_json(result.before),
            "after": _verdict_json(result.after),
            "sessions": result.sessions,
            "hypotheses": log,
            "changed_triples": {k: {"added": len(d.added), "removed": len(d.removed)} for k, d in diffs.items()},
        }
        (self.out / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        markdown = _markdown(self.gold, result, diffs) + "\n## Hypotheses\n\n" + hyp.render_log(log)
        (self.out / "report.md").write_text(markdown, encoding="utf-8")
        if (self.harness_dir / hyp.LOG_FILE).exists():
            shutil.copy(self.harness_dir / hyp.LOG_FILE, self.out / hyp.LOG_FILE)
        transcript = self.harness_dir / "transcript.log"
        if transcript.exists():
            shutil.copy(transcript, self.out / "transcript.log")


def _verdict_json(v: Verdict) -> dict[str, Any]:
    return {
        "train_passed": v.train_passed,
        "holdout_passed": v.holdout_passed,
        "new_findings": v.new_findings,
        "leaks": v.leaks,
        "ungrounded_terms": [{"term": t, "literal": lit} for t, lit in v.grounding.ungrounded],
        "unsourced_changes": [{"subject": sub, "why": why} for sub, why in v.grounding.unsourced],
        "parse_error": v.evaluation.parse_error,
        "results": v.evaluation.to_dict()["results"],
    }


def _markdown(gold: GoldSet, result: RunResult, diffs: dict) -> str:
    b, a = result.before, result.after
    n_t, n_h = len(gold.train), len(gold.holdout)
    lines = [
        f"# Update Ontology wrt Competency Questions: {gold.name}",
        "",
        "| | Before | After |",
        "|---|---|---|",
        f"| Train (shown to the agent) | {len(b.train_passed)}/{n_t} | {len(a.train_passed)}/{n_t} |",
        f"| Holdout (never shown) | {len(b.holdout_passed)}/{n_h} | {len(a.holdout_passed)}/{n_h} |",
        "",
        f"Agent sessions: {len(result.sessions)}. "
        f"Changed triples: ontology +{len(diffs['ontology'].added)}/-{len(diffs['ontology'].removed)}, "
        f"R2RML +{len(diffs['r2rml'].added)}/-{len(diffs['r2rml'].removed)}.",
        "",
        "## Questions",
        "",
        "| Id | Split | Before | After | Expected | Generated | After: verdict |",
        "|---|---|---|---|---|---|---|",
    ]
    before_by = {r.qid: r for r in b.evaluation.results}
    after_by = {r.qid: r for r in a.evaluation.results}
    for q in gold.questions:
        rb, ra = before_by.get(q.id), after_by.get(q.id)
        lines.append(
            f"| {q.id} | {q.split.value} | {'pass' if rb and rb.passed else 'fail'} | "
            f"{'pass' if ra and ra.passed else 'fail'} | {_md(format_expected(q))} | {_md(format_generated(ra))} | "
            f"{_md(ra.reason if ra else '')} |"
        )
    lines += ["", "The auto-modified ontology is in `fixed/`, with a triple-level diff of each file.", ""]
    return "\n".join(lines)


def _md(text: str) -> str:
    """Text safe inside a Markdown table cell."""
    return text.replace("|", "/").replace("\n", " ")


def _log(msg: str) -> None:
    print(f"[gold-set] {time.strftime('%H:%M:%S')} {msg}", flush=True)
