# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest
from coa_gold_set.kiro import metered_credits


def _metadata(*usage: dict) -> str:
    return json.dumps({"type": "metadata", "data": {"meteringUsage": list(usage)}})


def test_metered_credits_sums_credit_entries() -> None:
    line = _metadata(
        {"value": 0.25, "unit": "credit"},
        {"value": 0.5, "unit": "credit"},
        {"value": 9, "unit": "token"},
    )
    assert metered_credits(line) == pytest.approx(0.75)


@pytest.mark.parametrize(
    "line",
    [
        "not json",
        json.dumps({"type": "runFinished", "data": {}}),
        json.dumps({"type": "metadata", "data": {"contextUsagePercentage": 2}}),
        json.dumps({"type": "metadata", "data": {"meteringUsage": "bad"}}),
        _metadata({"value": "x", "unit": "credit"}),
    ],
)
def test_metered_credits_ignores_lines_without_usage(line: str) -> None:
    assert metered_credits(line) == 0.0
