# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Score one chatbot answer against its gold question.

The answer is the Tier-2 result: the rows the generated SQL returned. Matching is
deliberately strict about the SHAPE of the result, so a number that happens to
appear somewhere in a large result does not count as an answer:

- ``exact``: one row, and one of its cells equals the answer (strings compare
  case- and whitespace-insensitively).
- ``number``: one row, and one numeric cell is within ``tolerance`` of the answer.
  A fraction is also compared as a percentage (0.317 matches 31.7).
- ``set``: one column of the result holds exactly the expected values, in any order.
- ``rows``: the result has as many rows as expected, and each expected row matches
  a distinct result row: every expected cell equals a cell of that row, in any
  column order (numbers within ``tolerance``).
- ``refusal``: the chatbot returned no rows: COA's ``NOT_ANSWERABLE_*`` refusal row
  (the evaluator turns it into an empty answer), no SQL, an error, or an empty result.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .gold_set import GoldQuestion, Match


@dataclass
class Answer:
    """What the chatbot returned for one question."""

    rows: list[list[Any]] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    sql: str = ""
    error: str = ""
    tables: list[str] = field(default_factory=list)

    @property
    def refused(self) -> bool:
        """No rows came back."""
        return not self.rows


@dataclass
class Score:
    """The verdict for one question."""

    qid: str
    passed: bool
    reason: str


def score(question: GoldQuestion, answer: Answer) -> Score:
    """Compare ``answer`` with ``question``'s expected answer."""
    qid = question.id
    if question.match is Match.refusal:
        if answer.refused:
            return Score(qid, True, "declined as expected")
        return Score(qid, False, f"expected a refusal, got {len(answer.rows)} row(s)")
    if answer.refused:
        return Score(qid, False, f"no rows returned{': ' + answer.error if answer.error else ''}")
    tol = question.tolerance
    if question.match is Match.exact:
        return _single_row(qid, answer, lambda cell: _equal(cell, question.answer, tol), "exact value")
    if question.match is Match.number:
        target = float(question.answer)
        return _single_row(qid, answer, lambda cell: _number_matches(cell, target, tol), f"number {target:g}")
    if question.match is Match.set:
        return _set_matches(qid, answer, question.answer, tol)
    return _rows_match(qid, answer, question.answer, tol)


def _single_row(qid: str, answer: Answer, ok, what: str) -> Score:
    if len(answer.rows) != 1:
        return Score(qid, False, f"expected one row with the {what}, got {len(answer.rows)} rows")
    row = answer.rows[0]
    if any(ok(cell) for cell in row):
        return Score(qid, True, f"{what} found")
    return Score(qid, False, f"{what} not in the row {_show(row)}")


def _set_matches(qid: str, answer: Answer, expected: list[Any], tol: float) -> Score:
    width = max((len(r) for r in answer.rows), default=0)
    for col in range(width):
        values = [r[col] if col < len(r) else None for r in answer.rows]
        if _same_multiset(values, expected, tol):
            return Score(qid, True, f"column {col} holds the expected set")
    return Score(qid, False, f"no column holds the expected set of {len(expected)} value(s)")


def _rows_match(qid: str, answer: Answer, expected: list[list[Any]], tol: float) -> Score:
    if len(answer.rows) != len(expected):
        return Score(qid, False, f"expected {len(expected)} row(s), got {len(answer.rows)}")
    unused = list(range(len(answer.rows)))
    for exp_row in expected:
        hit = next((i for i in unused if _row_contains(answer.rows[i], exp_row, tol)), None)
        if hit is None:
            return Score(qid, False, f"no result row matches {_show(exp_row)}")
        unused.remove(hit)
    return Score(qid, True, "all rows match")


def _row_contains(row: list[Any], expected_cells: list[Any], tol: float) -> bool:
    free = list(row)
    for cell in expected_cells:
        idx = next((i for i, actual in enumerate(free) if _equal(actual, cell, tol)), None)
        if idx is None:
            return False
        free.pop(idx)
    return True


def _same_multiset(values: list[Any], expected: list[Any], tol: float) -> bool:
    if len(values) != len(expected):
        return False
    free = list(values)
    for cell in expected:
        idx = next((i for i, actual in enumerate(free) if _equal(actual, cell, tol)), None)
        if idx is None:
            return False
        free.pop(idx)
    return True


def _equal(actual: Any, expected: Any, tol: float) -> bool:
    a_num, e_num = _as_number(actual), _as_number(expected)
    if a_num is not None and e_num is not None:
        return math.isclose(a_num, e_num, abs_tol=tol, rel_tol=0.0) or a_num == e_num
    return _norm(actual) == _norm(expected)


def _number_matches(cell: Any, target: float, tol: float) -> bool:
    value = _as_number(cell)
    if value is None:
        return False
    close = lambda v: abs(v - target) <= tol + 1e-9  # noqa: E731
    return close(value) or (abs(value) <= 1.0 and close(value * 100.0))


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float | Decimal):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", ""))
        except ValueError:
            return None
    return None


def _norm(value: Any) -> str:
    return " ".join(str(value).split()).casefold()


def _show(row: list[Any]) -> str:
    text = ", ".join(str(c) for c in row)
    return f"[{text[:200]}{'…' if len(text) > 200 else ''}]"
