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
from typing import Any

from . import hypotheses as hyp
from . import sqlfirst
from .diff import diff_turtle, find_leaks
from .evaluator import Evaluation, Evaluator, QuestionResult
from .executors import Target
from .gold_set import GoldQuestion
from .grounding import (
    Schema,
    doc_texts,
    evaluate_grounding,
    log_evidence,
    profile,
    read_schema,
    render_grounding,
)
from .sandbox import EmbeddingCache
from .turtle_layout import split_subjects

HARNESS_ENV = "COA_GOLD_SET_HARNESS"
# Every gold question, train and holdout, for the leak check only. The harness checks
# leaks against all of them, so the agent's tools must too, or a hypothesis `try` keeps
# is one the harness rejects. It lives in the harness directory, which the agent cannot
# read; reports name a holdout question's leaking text, never the question.
LEAK_QUESTIONS = "leak_check.json"


def leak_questions(harness: Path, fallback: list[GoldQuestion]) -> list[GoldQuestion]:
    """The questions the leak check uses: every gold question when the harness wrote them."""
    path = harness / LEAK_QUESTIONS
    if not path.exists():
        return fallback
    return [GoldQuestion.model_validate(q) for q in json.loads(path.read_text("utf-8"))]


def leak_line(lk: Any, train_ids: set[str]) -> str:
    """One leak for the agent: the question id only when it is one the agent was shown."""
    whose = f" of {lk.qid}" if lk.qid in train_ids else " of a question you are not shown"
    return f"{lk.kind}{whose} in {lk.literal[:160]!r}"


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
    except Exception as e:  # noqa: BLE001 — the agent must see why, not a traceback
        print(f"PROFILE FAILED: {type(e).__name__}: {str(e)[:500]}")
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
    known = "\n".join([original_onto, original_r2rml, *docs.values()])
    leaks = find_leaks(added, leak_questions(harness, questions), known)
    if leaks:
        shown_ids = {q.id for q in questions}
        lines.append(f"ANSWER LEAKS ({len(leaks)}) — a candidate that writes gold answers or questions is rejected:")
        lines += [f"  - {leak_line(lk, shown_ids)}" for lk in leaks[:20]]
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
        lines += question_lines(r)
    return "\n".join(lines) + "\n"


def question_lines(r: QuestionResult) -> list[str]:
    """One question's verdict, SQL and first rows, as the agent reads them."""
    lines = ["", f"[{'PASS' if r.passed else 'FAIL'}] {r.qid}: {r.question}", f"  verdict: {r.reason}"]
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
    return lines


def _setup(harness: Path) -> tuple[Target, Schema, list[GoldQuestion], dict[str, Any]]:
    config = json.loads((harness / "config.json").read_text(encoding="utf-8"))
    train = [GoldQuestion.model_validate(q) for q in json.loads((harness / "train.json").read_text("utf-8"))]
    schema = read_schema((harness / "original" / "r2rml.ttl").read_text("utf-8"))
    return Target.model_validate(config["target"]), schema, train, config


def run_sql(workspace: Path, harness: Path) -> int:
    """SQL first: run the agent's read-only query in query.sql and match it against the train answers."""
    target, schema, train, _ = _setup(harness)
    try:
        sql = sqlfirst.read_query(workspace)
        # The firewall logs to stdout; keep that out of what the agent reads.
        with (harness / "checker.log").open("a", encoding="utf-8") as log, contextlib.redirect_stdout(log):
            tables, columns = sqlfirst.check_query(sql, schema, target.dialect, target.namespace or "")
    except sqlfirst.QueryRefused as e:
        print(f"SQL REFUSED: {e}")
        return 0
    try:
        with (harness / "checker.log").open("a", encoding="utf-8") as log, contextlib.redirect_stdout(log):
            result_columns, rows, cut = sqlfirst.run_query(target, schema, sql, tables)
    except Exception as e:  # noqa: BLE001 — a database error is the agent's to fix
        print(f"SQL FAILED: {type(e).__name__}: {str(e)[:500]}")
        return 0
    from .grounding import read_evidence

    qid = sqlfirst.next_query_id(read_evidence(harness))
    matches = sqlfirst.matching_answers(result_columns, rows, train)
    text = sqlfirst.render(qid, sql, result_columns, rows, cut, matches)
    log_evidence(
        harness,
        {
            "kind": "sql",
            "id": qid,
            "sql": sql,
            "tables": tables,
            "columns": columns,
            "result_columns": result_columns,
            "rows": rows[: sqlfirst.MAX_ROWS_SHOWN],
            "row_count": len(rows),
            "cut": cut,
            "matches": matches,
            "text": text,
        },
    )
    print(text, end="")
    return 0


def run_find(harness: Path, number_text: str, table: str | None) -> int:
    """Where a number (typically a train answer) occurs in the data."""
    target, schema, _, _ = _setup(harness)
    try:
        number = hyp.parse_number(number_text)
        if table and table not in schema.tables:
            raise ValueError(f"unknown table {table!r}; mapped tables: {', '.join(sorted(schema.tables))}")
        with (harness / "checker.log").open("a", encoding="utf-8") as log, contextlib.redirect_stdout(log):
            index = hyp.load_value_index(harness, target, schema)
    except ValueError as e:
        print(f"FIND REFUSED: {e}")
        return 0
    except Exception as e:  # noqa: BLE001 — the agent must see why, not a traceback
        print(f"FIND FAILED: {type(e).__name__}: {str(e)[:500]}")
        return 0
    text = hyp.render_find(number, hyp.find(index, number, table))
    log_evidence(harness, {"kind": "find", "number": number, "text": text})
    print(text, end="")
    return 0


def run_try(workspace: Path, harness: Path, ids: list[str]) -> int:
    """Test the workspace ontology as a hypothesis against the last accepted one."""
    target, schema, train, config = _setup(harness)
    by_id = {q.id: q for q in train}
    unknown = [i for i in ids if i not in by_id]
    if unknown:
        print(f"TRY REFUSED: not train question id(s): {', '.join(unknown)}")
        return 0
    ontology = (workspace / "ontology.ttl").read_text(encoding="utf-8")
    r2rml = (workspace / "r2rml.ttl").read_text(encoding="utf-8")
    acc_onto, acc_r2rml = hyp.accepted(harness)
    try:
        changed = hyp.changed_subjects(acc_onto, ontology) | hyp.changed_subjects(acc_r2rml, r2rml)
    except Exception as e:  # noqa: BLE001 — a broken edit is reported, not raised
        print(f"TRY REFUSED: the candidate does not parse ({type(e).__name__}: {str(e)[:300]}). Fix it and try again.")
        return 0
    if not changed:
        print("TRY REFUSED: nothing changed since the last kept hypothesis. Edit ontology.ttl first.")
        return 0
    hid = hyp.next_id(harness)
    note = hyp.read_note(workspace)
    before = hyp.accepted_results(harness)
    tested = ids or [q.id for q in train]
    guarded = [q for q in hyp.guard_questions(before, hyp.touched_tables(changed, schema)) if q not in tested]
    asked = [by_id[q] for q in dict.fromkeys(tested + guarded) if q in by_id]
    evaluator = Evaluator(target, EmbeddingCache(harness / "embeddings.jsonl"), model_id=config.get("model_id"))
    with (harness / "checker.log").open("a", encoding="utf-8") as log, contextlib.redirect_stdout(log):
        ev = evaluator.evaluate(ontology, r2rml, asked)
    if ev.parse_error:
        print(f"TRY REFUSED: {ev.parse_error}. Fix it and try again.")
        return 0
    shown = [r.sql for r in ev.results if r.sql]
    shown += [" ".join(map(str, r.columns)) + " " + " ".join(map(str, row)) for r in ev.results for row in r.rows]
    log_evidence(harness, {"kind": "check", "qids": [r.qid for r in ev.results], "text": "\n".join(shown)})

    # The same guards the harness applies, so a kept hypothesis is one it will accept.
    invalid: list[str] = []
    baseline = set(json.loads((harness / "baseline_findings.json").read_text("utf-8")))
    invalid += [f"new validation error {f.code}: {f.message}" for f in ev.findings if f.key not in baseline]
    original_onto = (harness / "original" / "ontology.ttl").read_text("utf-8")
    original_r2rml = (harness / "original" / "r2rml.ttl").read_text("utf-8")
    added = diff_turtle(original_onto, ontology).added_literals + diff_turtle(original_r2rml, r2rml).added_literals
    docs = doc_texts(harness)
    known = "\n".join([original_onto, original_r2rml, *docs.values()])
    invalid += [f"leak: {leak_line(lk, set(by_id))}" for lk in find_leaks(added, leak_questions(harness, train), known)]
    grounding = evaluate_grounding(
        harness, original_onto, original_r2rml, ontology, added, [q.question for q in train], set(by_id)
    )
    invalid += render_grounding(grounding)

    after = {r.qid: r.passed for r in ev.results}
    gained, lost, kept = hyp.decide(before, after, tested, guarded)
    decision = hyp.Decision(
        hypothesis=hid,
        note=note,
        tested=tested,
        guarded=guarded,
        gained=gained,
        lost=lost,
        kept=kept and not invalid,
        invalid=invalid,
        changed=sorted(str(s).rsplit("#", 1)[-1] for s in changed),
    )
    if decision.invalid:
        pass  # leave the workspace as it is, so the agent can fix the citations or wording
    elif decision.kept:
        hyp.keep(harness, ontology, r2rml, {r.qid: {"passed": r.passed, "sql": r.sql} for r in ev.results})
    else:
        hyp.roll_back(harness, workspace)
    passed_now = sum(1 for r in hyp.accepted_results(harness).values() if r.get("passed"))
    hyp.record(harness, decision, {"train_passed_after": passed_now})

    lines = [
        f"HYPOTHESIS {hid}: {decision.outcome.upper()}. Gained: {', '.join(gained) or 'none'}. "
        f"Lost: {', '.join(lost) or 'none'}. Tested {len(tested)} question(s), re-checked {len(guarded)} passing "
        f"question(s) the change could affect. Train questions passing with the kept hypotheses: "
        f"{passed_now}/{len(train)}."
    ]
    if decision.invalid:
        lines.append("INVALID — the harness would reject this candidate. Fix these, then try again:")
        lines += [f"  {x}" for x in decision.invalid]
    elif not decision.kept:
        lines.append(
            "ROLLED BACK — ontology.ttl and r2rml.ttl are the last kept state again. Form a different "
            "hypothesis (another column, code or join) and try it."
        )
    show = set(tested) | set(lost)
    for r in ev.results:
        if r.qid in show:
            lines += question_lines(r)
    print("\n".join(lines) + "\n", end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m coa_gold_set.checker``."""
    args = list(sys.argv[1:] if argv is None else argv)
    usage = (
        "usage: python -m coa_gold_set.checker check [question-id ...]\n"
        "       python -m coa_gold_set.checker profile <table> [column ...]\n"
        "       python -m coa_gold_set.checker find <number> [table]\n"
        "       python -m coa_gold_set.checker sql   (runs the SELECT in query.sql)\n"
        "       python -m coa_gold_set.checker try [question-id ...]"
    )
    commands = ("check", "profile", "find", "sql", "try")
    if not args or args[0] not in commands or (args[0] in ("profile", "find") and len(args) < 2):
        print(usage, file=sys.stderr)
        return 2
    harness = os.environ.get(HARNESS_ENV)
    if not harness:
        print(f"{HARNESS_ENV} is not set", file=sys.stderr)
        return 2
    from .logs import configure

    configure(Path(harness) / "checker.log")
    if args[0] == "find":
        return run_find(Path(harness), args[1], args[2] if len(args) > 2 else None)
    if args[0] == "sql":
        return run_sql(Path.cwd(), Path(harness))
    if args[0] == "try":
        return run_try(Path.cwd(), Path(harness), args[1:])
    if args[0] == "profile":
        return run_profile(Path(harness), args[1], args[2:])
    evaluation, report = run_check(Path.cwd(), Path(harness), args[1:] or None)
    if evaluation.parse_error and not report:
        report = f"CANDIDATE REJECTED: {evaluation.parse_error}\n"
    print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
