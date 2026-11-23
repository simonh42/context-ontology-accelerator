# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One-line text for a gold question's expected answer and the answer COA generated."""

from __future__ import annotations

from typing import Any

from .evaluator import QuestionResult
from .gold_set import GoldQuestion, Match

MAX_ROWS = 5
MAX_CHARS = 300


def _cell(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(round(value, 4))
    return str(value)


def _rows_text(rows: list[list[Any]]) -> str:
    shown = "; ".join(", ".join(_cell(c) for c in row) for row in rows[:MAX_ROWS])
    return shown + (f"; … ({len(rows) - MAX_ROWS} more)" if len(rows) > MAX_ROWS else "")


def _clip(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1] + "…"


def format_expected(question: GoldQuestion) -> str:
    """The gold answer: a number or text as is, rows as ``a, b; c, d``, a refusal as ``(refusal)``."""
    if question.match is Match.refusal:
        return "(refusal)"
    answer = question.answer
    if answer is None:
        return ""
    if isinstance(answer, list):
        rows = [r if isinstance(r, list) else [r] for r in answer]
        return _clip(_rows_text(rows))
    return _clip(_cell(answer))


def format_generated(result: QuestionResult | None) -> str:
    """What the generated SQL returned, or why there was no answer."""
    if result is None:
        return ""
    if result.rows:
        return _clip(_rows_text(result.rows))
    return _clip(result.error) if result.error else "(no rows)"
