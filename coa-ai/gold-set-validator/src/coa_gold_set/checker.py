# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The agent's only tool: check the workspace's candidate against the train questions.

Run from the workspace directory::

    python -m coa_gold_set.checker check            # every train question
    python -m coa_gold_set.checker check q1 q4      # just these

It reads ``ontology.ttl`` and ``r2rml.ttl`` from the current directory and
everything else (the questions, the target database, the baseline findings) from
the harness directory named by ``COA_GOLD_SET_HARNESS``, which is outside the
workspace: the agent cannot edit what it is judged against. The harness re-runs
the same check itself and only its result counts.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path

from .diff import diff_turtle, find_leaks
from .evaluator import Evaluation, Evaluator
from .executors import Target
from .gold_set import GoldQuestion
from .grounding import doc_texts, evaluate_grounding, log_evidence, profile, read_schema, render_grounding
from .sandbox import EmbeddingCache
from .turtle_layout import split_subjects

HARNESS_ENV = "COA_GOLD_SET_HARNESS"


def run_check(workspace: Path, harness: Path, only: list[str] | None = None) -> tuple[Evaluation, str]:
    """Evaluate the workspace candidate; returns the evaluation and a readable report."""
    config = json.loads((harness / "config.json").read_text(encoding="utf-8"))
    questions = [GoldQuestion.model_validate(q) for q in json.loads((harness / "train.json").read_text("utf-8"))]
    if only:
        unknown = sorted(set(only) - {q.id for q in questions})
        if unknown:
            return Evaluation([], [], 0, parse_error=f"unknown question id(s): {', '.join(unknown)}"), ""
        questions = [q for q in questions if q.id in only]
    ontology = (workspace / "ontology.ttl").read_text(encoding="utf-8")
    r2rml = (workspace / "r2rml.ttl").read_text(encoding="utf-8")
    evaluator = Evaluator(
        Target.model_validate(config["target"]),
        EmbeddingCache(harness / "embeddings.jsonl"),
        model_id=config.get("model_id"),
    )
    # Libraries print metric lines (CloudWatch EMF) to stdout; keep them out of the report.
    with (harness / "checker.log").open("a", encoding="utf-8") as log, contextlib.redirect_stdout(log):
        evaluation = evaluator.evaluate(ontology, r2rml, questions)
    baseline = set(json.loads((harness / "baseline_findings.json").read_text("utf-8")))
    return evaluation, render(evaluation, baseline, harness, ontology, r2rml, questions)


def run_profile(harness: Path, table: str, columns: list[str]) -> int:
    """Profile one mapped table of the ORIGINAL mapping (the agent cannot point it elsewhere)."""
    config = json.loads((harness / "config.json").read_text(encoding="utf-8"))
    schema = read_schema((harness / "original" / "r2rml.ttl").read_text("utf-8"))
    target = Target.model_validate(config["target"])
    try:
        with (harness / "checker.log").open("a", encoding="utf-8") as log, contextlib.redirect_stdout(log):
            text = profile(target, schema, table, columns or None)
    except ValueError as e:
        print(f"PROFILE REFUSED: {e}")
        return 0
    log_evidence(harness, {"kind": "profile", "table": table, "columns": columns, "text": text})
    print(text, end="")
    return 0


def render(
    ev: Evaluation,
    baseline: set[str],
    harness: Path,
    ontology: str,
    r2rml: str,
    questions: list[GoldQuestion],
) -> str:
    """The report the agent reads."""
    if ev.parse_error:
        return f"CANDIDATE REJECTED: {ev.parse_error}\n"
    lines: list[str] = []
    passed = len(ev.passed)
    lines.append(f"{passed}/{len(ev.results)} questions answered correctly; {ev.mapped_classes} mapped class(es).")
    new = [f for f in ev.findings if f.key not in baseline]
    if new:
        lines.append(f"NEW VALIDATION ERRORS ({len(new)}) — a candidate with new errors is rejected:")
        lines += [f"  - {f.code}: {f.message} ({f.subject or '-'})" for f in new[:20]]
    original_onto = (harness / "original" / "ontology.ttl").read_text("utf-8")
    original_r2rml = (harness / "original" / "r2rml.ttl").read_text("utf-8")
    added = diff_turtle(original_onto, ontology).added_literals + diff_turtle(original_r2rml, r2rml).added_literals
    docs = doc_texts(harness)
    train = json.loads((harness / "train.json").read_text("utf-8"))
    leaks = find_leaks(added, questions, "\n".join([original_onto, original_r2rml, *docs.values()]))
    if leaks:
        lines.append(f"ANSWER LEAKS ({len(leaks)}) — a candidate that writes gold answers or questions is rejected:")
        lines += [f"  - {lk.qid}: {lk.kind} {lk.value!r} in {lk.literal!r}" for lk in leaks[:20]]
    # What the agent is shown here becomes material it may cite and draw terms from.
    shown = [r.sql for r in ev.results if r.sql]
    shown += [" ".join(map(str, r.columns)) + " " + " ".join(map(str, row)) for r in ev.results for row in r.rows]
    log_evidence(harness, {"kind": "check", "qids": [r.qid for r in ev.results], "text": "\n".join(shown)})
    lines += render_grounding(
        evaluate_grounding(
            harness,
            original_onto,
            original_r2rml,
            ontology,
            added,
            [q["question"] for q in train],
            {q["id"] for q in train},
        )
    )
    for name, text in (("ontology.ttl", ontology), ("r2rml.ttl", r2rml)):
        split = split_subjects(text)
        if split:
            lines.append(
                f"EDIT IN PLACE ({len(split)}) — {name} describes these subjects in more than one statement. "
                "Merge the added lines into the subject's existing statement and delete the extra one "
                "(this does not reject the candidate):"
            )
            lines += [f"  - {s.subject}: statements at lines {', '.join(map(str, s.lines))}" for s in split[:20]]
            if len(split) > 20:
                lines.append(f"  … {len(split) - 20} more")
    for r in ev.results:
        lines.append("")
        lines.append(f"[{'PASS' if r.passed else 'FAIL'}] {r.qid}: {r.question}")
        lines.append(f"  verdict: {r.reason}")
        if r.error:
            lines.append(f"  error: {r.error[:500]}")
        if r.retrieved_tables:
            lines.append(f"  retrieved tables: {', '.join(r.retrieved_tables)}")
        if r.sql:
            lines.append("  sql: " + " ".join(r.sql.split())[:1500])
        if r.rows:
            lines.append(f"  columns: {r.columns}")
            for row in r.rows[:5]:
                lines.append(f"  row: {row}")
            if len(r.rows) > 5:
                lines.append(f"  … {len(r.rows) - 5} more row(s) shown of the first 20")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m coa_gold_set.checker``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in ("check", "profile") or (args[0] == "profile" and len(args) < 2):
        print(
            "usage: python -m coa_gold_set.checker check [question-id ...]\n"
            "       python -m coa_gold_set.checker profile <table> [column ...]",
            file=sys.stderr,
        )
        return 2
    harness = os.environ.get(HARNESS_ENV)
    if not harness:
        print(f"{HARNESS_ENV} is not set", file=sys.stderr)
        return 2
    from .logs import configure

    configure(Path(harness) / "checker.log")
    if args[0] == "profile":
        return run_profile(Path(harness), args[1], args[2:])
    evaluation, report = run_check(Path.cwd(), Path(harness), args[1:] or None)
    if evaluation.parse_error and not report:
        report = f"CANDIDATE REJECTED: {evaluation.parse_error}\n"
    print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
