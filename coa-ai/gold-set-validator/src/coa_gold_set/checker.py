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
from . import sqlfirst, waves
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


def candidate_problems(
    harness: Path, train: list[GoldQuestion], ontology: str, r2rml: str, findings: list[Any] | None = None
) -> list[str]:
    """Why the harness would reject a candidate: new validation errors, leaks, ungrounded or uncited changes."""
    problems: list[str] = []
    if findings is not None:
        baseline = set(json.loads((harness / "baseline_findings.json").read_text("utf-8")))
        problems += [f"new validation error {f.code}: {f.message}" for f in findings if f.key not in baseline]
    original_onto = (harness / "original" / "ontology.ttl").read_text("utf-8")
    original_r2rml = (harness / "original" / "r2rml.ttl").read_text("utf-8")
    added = diff_turtle(original_onto, ontology).added_literals + diff_turtle(original_r2rml, r2rml).added_literals
    docs = doc_texts(harness)
    known = "\n".join([original_onto, original_r2rml, *docs.values()])
    ids = {q.id for q in train}
    problems += [f"leak: {leak_line(lk, ids)}" for lk in find_leaks(added, leak_questions(harness, train), known)]
    grounding = evaluate_grounding(
        harness, original_onto, original_r2rml, ontology, added, [q.question for q in train], ids
    )
    problems += render_grounding(grounding)
    return problems


def run_propose(workspace: Path, harness: Path) -> int:
    """Record the workspace ontology as the next candidate of this wave and reset the workspace."""
    _, _, train, config = _setup(harness)
    size = waves.wave_size(config)
    state = waves.read_state(harness)
    if len(state["candidates"]) >= size:
        print(f"PROPOSE REFUSED: wave {state['wave']} already has {size} candidates. Run `wave` to score them.")
        return 0
    ontology = (workspace / "ontology.ttl").read_text(encoding="utf-8")
    r2rml = (workspace / "r2rml.ttl").read_text(encoding="utf-8")
    acc_onto, acc_r2rml = hyp.accepted(harness)
    try:
        changed = hyp.changed_subjects(acc_onto, ontology) | hyp.changed_subjects(acc_r2rml, r2rml)
    except Exception as e:  # noqa: BLE001 — a broken edit is reported, not raised
        print(f"PROPOSE REFUSED: the candidate does not parse ({type(e).__name__}: {str(e)[:300]}). Fix it.")
        return 0
    if not changed:
        print("PROPOSE REFUSED: nothing changed from the current ontology. Edit ontology.ttl first.")
        return 0
    note = hyp.read_note(workspace)
    if not note:
        print(f"PROPOSE REFUSED: describe this hypothesis in {hyp.HYPOTHESIS_NOTE} first.")
        return 0
    if any(c["note"] == note for c in state["candidates"]):
        print(f"PROPOSE REFUSED: {hyp.HYPOTHESIS_NOTE} is the same as an earlier candidate's. Describe this one.")
        return 0
    changed_names = sorted(str(s).rsplit("#", 1)[-1] for s in changed)
    problems = candidate_problems(harness, train, ontology, r2rml)
    # Candidates waiting in this wave are not in the log yet; number past them.
    hid = f"H{len(hyp.read_log(harness)) + len(state['candidates']) + 1}"
    if problems:
        decision = hyp.Decision(hid, note, [], [], [], [], False, invalid=problems, changed=changed_names)
        hyp.record(harness, decision, {"wave": state["wave"]})
        lines = [f"HYPOTHESIS {hid}: INVALID — not added to wave {state['wave']}. Fix these and propose again:"]
        print("\n".join(lines + [f"  {p}" for p in problems]) + "\n", end="")
        return 0
    slot, state = waves.add_candidate(harness, hid, note, changed_names, ontology, r2rml)
    hyp.roll_back(harness, workspace)
    (workspace / hyp.HYPOTHESIS_NOTE).write_text("", encoding="utf-8")
    left = size - slot
    print(
        f"CANDIDATE {slot}/{size} of wave {state['wave']} recorded as {hid}. ontology.ttl and r2rml.ttl are the "
        "current ontology again, so the next candidate starts from the same base. "
        + (
            f"Write up to {left} more different hypotheses (propose each), then run `wave`."
            if left
            else "The wave is full: run `wave` to score it."
        )
        + "\n",
        end="",
    )
    return 0


def run_wave(workspace: Path, harness: Path) -> int:
    """Score the current ontology and every candidate on all train questions; keep the best real gain."""
    target, _, train, config = _setup(harness)
    state = waves.read_state(harness)
    cands = state["candidates"]
    if not cands:
        print("WAVE REFUSED: no candidates yet. Write a hypothesis, then run `propose`.")
        return 0
    evaluator = Evaluator(
        target,
        EmbeddingCache(harness / "embeddings.jsonl"),
        model_id=config.get("model_id"),
        concurrency=waves.WAVE_CONCURRENCY,
    )
    acc_onto, acc_r2rml = hyp.accepted(harness)

    def score(onto: str, r2rml: str) -> tuple[dict[str, bool], Any]:
        with (harness / "checker.log").open("a", encoding="utf-8") as log, contextlib.redirect_stdout(log):
            ev = evaluator.evaluate(onto, r2rml, train)
        return {r.qid: r.passed for r in ev.results}, ev

    base, base_ev = score(acc_onto, acc_r2rml)
    base_score = waves.passed(base)
    scored: list[waves.Scored] = []
    evs: dict[int, Any] = {}
    for c in cands:
        onto, r2rml = waves.candidate_files(harness, c["slot"])
        results, ev = score(onto, r2rml)
        problems = (
            [f"rejected: {ev.parse_error}"]
            if ev.parse_error
            else candidate_problems(harness, train, onto, r2rml, ev.findings)
        )
        scored.append(waves.Scored(c["slot"], c["hypothesis"], waves.passed(results), results, problems))
        evs[c["slot"]] = ev
    best = waves.choose(base_score, scored)
    decision = waves.WaveDecision(base_score=base_score, winner=None, best=best)
    by_slot = {s.slot: s for s in scored}
    if best is not None and by_slot[best].score > base_score:
        # Best of several noisy scores beats the baseline by chance; a second,
        # independent scoring of the two has to agree.
        onto, r2rml = waves.candidate_files(harness, best)
        confirm, confirm_ev = score(onto, r2rml)
        base2, _ = score(acc_onto, acc_r2rml)
        decision.confirm_score, decision.confirm_base_score = waves.passed(confirm), waves.passed(base2)
        if decision.confirm_score > decision.confirm_base_score:
            decision.winner = best
            hyp.keep(harness, onto, r2rml, {r.qid: {"passed": r.passed, "sql": r.sql} for r in confirm_ev.results})
    shown = [r.sql for ev in [base_ev, *evs.values()] for r in ev.results if r.sql]
    log_evidence(harness, {"kind": "check", "qids": [q.id for q in train], "text": "\n".join(shown)})

    for c in cands:
        s = by_slot[c["slot"]]
        outcome, why = decision.outcome(s)
        gained, lost = waves.gained_lost(base, s.results)
        d = hyp.Decision(
            c["hypothesis"],
            c["note"],
            [q.id for q in train],
            [],
            gained,
            lost,
            outcome == "kept",
            invalid=s.problems,
            changed=c["changed"],
        )
        hyp.record(
            harness,
            d,
            {
                "wave": state["wave"],
                "outcome_detail": why,
                "score": s.score,
                "base_score": base_score,
                "confirm_score": decision.confirm_score if s.slot == best else None,
                "confirm_base_score": decision.confirm_base_score if s.slot == best else None,
                "train_passed_after": (decision.confirm_score if decision.winner else base_score),
                **({"outcome": outcome} if outcome == "outranked" else {}),
            },
        )
    waves.next_wave(harness)
    hyp.roll_back(harness, workspace)

    n = len(train)
    lines = [f"WAVE {state['wave']}: the current ontology answered {base_score}/{n} train questions."]
    for s in sorted(scored, key=lambda s: (-s.score, s.slot)):
        outcome, why = decision.outcome(s)
        lines.append(f"  {s.hypothesis}: {s.score}/{n} — {outcome.upper()}: {why}")
        lines += [f"      {p}" for p in s.problems[:6]]
    if decision.winner:
        lines.append(
            f"KEPT {by_slot[decision.winner].hypothesis}. ontology.ttl and r2rml.ttl now hold it. Start wave "
            f"{state['wave'] + 1} from here: propose new hypotheses for the questions that still fail."
        )
        failing_ev = evs[decision.winner]
    else:
        lines.append(
            f"NOTHING KEPT. The current ontology is unchanged. Start wave {state['wave'] + 1} with different "
            "hypotheses (other columns, codes, joins or tables)."
        )
        failing_ev = base_ev
    for r in failing_ev.results:
        if not r.passed:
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
        "       python -m coa_gold_set.checker propose   (adds ontology.ttl to this wave)\n"
        "       python -m coa_gold_set.checker wave      (scores the wave)"
    )
    commands = ("check", "profile", "find", "sql", "propose", "wave")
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
    if args[0] == "propose":
        return run_propose(Path.cwd(), Path(harness))
    if args[0] == "wave":
        return run_wave(Path.cwd(), Path(harness))
    if args[0] == "profile":
        return run_profile(Path(harness), args[1], args[2:])
    evaluation, report = run_check(Path.cwd(), Path(harness), args[1:] or None)
    if evaluation.parse_error and not report:
        report = f"CANDIDATE REJECTED: {evaluation.parse_error}\n"
    print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
