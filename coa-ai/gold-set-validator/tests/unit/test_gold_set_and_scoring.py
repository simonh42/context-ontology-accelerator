# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path

import pytest
from coa_gold_set.gold_set import GoldQuestion, GoldSet, Match, load_gold_set
from coa_gold_set.scoring import Answer, score
from pydantic import ValidationError

pytestmark = pytest.mark.unit

EXAMPLE = Path(__file__).resolve().parents[4] / "docs" / "design" / "gold-set.example.yaml"


def q(**kw) -> GoldQuestion:
    return GoldQuestion.model_validate({"id": "q1", "question": "How many?", **kw})


class TestGoldSet:
    def test_example_file_loads(self):
        gold = load_gold_set(EXAMPLE)
        assert gold.train and gold.holdout
        assert all(x.split.value == "holdout" for x in gold.holdout)

    def test_agent_view_hides_reference_sql_and_notes(self):
        view = q(answer=5, match="number", reference_sql="SELECT 5", notes="secret").for_agent()
        assert view == {"id": "q1", "question": "How many?", "match": "number", "expected_answer": 5}

    def test_refusal_takes_no_answer(self):
        with pytest.raises(ValidationError):
            q(match="refusal", answer=3)

    @pytest.mark.parametrize(
        "kw",
        [
            {"match": "number", "answer": "many"},
            {"match": "rows", "answer": [1, 2]},
            {"match": "set", "answer": 3},
            {"match": "exact"},
            {"id": "bad id", "answer": 1},
        ],
    )
    def test_invalid_questions(self, kw):
        with pytest.raises(ValidationError):
            q(**kw)

    def test_duplicate_ids_rejected(self):
        with pytest.raises(ValidationError):
            GoldSet(name="x", questions=[q(answer=1), q(answer=2)])


class TestScoring:
    def test_number_needs_one_row(self):
        assert score(q(answer=15560, match="number"), Answer(rows=[[15560]])).passed
        assert not score(q(answer=15560, match="number"), Answer(rows=[[15560], [1]])).passed

    def test_number_tolerance_and_fraction_as_percent(self):
        question = q(answer=31.7, match="number", tolerance=0.1)
        assert score(question, Answer(rows=[[31.66]])).passed
        assert score(question, Answer(rows=[[0.3171]])).passed
        assert not score(question, Answer(rows=[[37.0]])).passed

    def test_number_from_string_and_decimal(self):
        from decimal import Decimal

        assert score(q(answer=2137, match="number"), Answer(rows=[["2,137"]])).passed
        assert score(q(answer=2137, match="number"), Answer(rows=[[Decimal("2137")]])).passed

    def test_exact_is_case_insensitive(self):
        assert score(q(answer="Iron Maiden"), Answer(rows=[["iron  maiden", 21]])).passed

    def test_rows_any_column_order(self):
        question = q(answer=[["female", 121.5], ["male", 126.4]], match="rows", tolerance=0.1)
        assert score(question, Answer(rows=[[126.38, "Male"], [121.5, "Female"]])).passed
        assert not score(question, Answer(rows=[[126.4, "male"]])).passed
        assert not score(question, Answer(rows=[[126.4, "male"], [126.4, "male"]])).passed

    def test_set(self):
        question = q(answer=["a", "b"], match="set")
        assert score(question, Answer(rows=[[1, "b"], [2, "a"]])).passed
        assert not score(question, Answer(rows=[[1, "b"], [2, "c"]])).passed

    def test_refusal(self):
        question = q(match="refusal")
        assert score(question, Answer(rows=[], error="no SQL")).passed
        assert not score(question, Answer(rows=[[1]])).passed

    def test_no_rows_fails_an_answerable_question(self):
        verdict = score(q(answer=1, match="number"), Answer(rows=[], error="boom"))
        assert not verdict.passed and "boom" in verdict.reason

    def test_match_enum_values(self):
        assert {m.value for m in Match} == {"exact", "number", "set", "rows", "refusal"}
