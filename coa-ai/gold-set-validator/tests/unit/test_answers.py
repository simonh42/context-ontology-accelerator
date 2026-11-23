# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from coa_gold_set.answers import format_expected, format_generated
from coa_gold_set.evaluator import QuestionResult
from coa_gold_set.gold_set import GoldQuestion

pytestmark = pytest.mark.unit


def _q(**kw):
    return GoldQuestion(id="q", question="?", **kw)


def _r(**kw):
    return QuestionResult(qid="q", question="?", passed=False, reason="", **kw)


class TestExpected:
    def test_number(self):
        assert format_expected(_q(answer=15560, match="number")) == "15560"

    def test_rows(self):
        q = _q(answer=[["female", 121.8], ["male", 126.7]], match="rows")
        assert format_expected(q) == "female, 121.8; male, 126.7"

    def test_refusal(self):
        assert format_expected(_q(match="refusal")) == "(refusal)"


class TestGenerated:
    def test_whole_float_has_no_decimal_point(self):
        assert format_generated(_r(rows=[[15560.0]])) == "15560"

    def test_long_result_is_cut_to_five_rows(self):
        text = format_generated(_r(rows=[[i] for i in range(8)]))
        assert text == "0; 1; 2; 3; 4; … (3 more)"

    def test_null_cell(self):
        assert format_generated(_r(rows=[["a", None]])) == "a, NULL"

    def test_declined_shows_the_reason(self):
        assert format_generated(_r(error="declined: NOT_ANSWERABLE_FIELD: no age field")).startswith("declined:")

    def test_no_rows_and_no_error(self):
        assert format_generated(_r()) == "(no rows)"

    def test_missing_result(self):
        assert format_generated(None) == ""
