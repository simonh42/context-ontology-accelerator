# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from types import SimpleNamespace

from coa_gold_set import evaluator as ev


def _result(**kw):
    base = {
        "retrieved_tables": ["a", "b"],
        "expanded_tables": ["a", "b", "c"],
        "ddl_context": "a: id\nb: id",
        "trace_steps": [
            {"step": "embed", "status": "ok", "ms": 3},
            {"step": "retrieve", "status": "ok", "ms": 9, "tables": ["a", "b"], "kept": 2},
            {"step": "graph_expand", "status": "ok", "added": ["c"]},
            {"step": "generate_sql", "status": "ok", "ms": 800},
        ],
    }
    return SimpleNamespace(**{**base, **kw})


def test_writer_record_keeps_retrieval_expansion_and_prompt_only() -> None:
    rec = ev.writer_record(_result())
    assert rec["retrieved"] == ["a", "b"] and rec["expanded"] == ["a", "b", "c"]
    assert rec["prompt"] == "a: id\nb: id"
    assert [s["step"] for s in rec["steps"]] == ["retrieve", "graph_expand"]
    assert all("ms" not in s for s in rec["steps"])


def test_writer_record_caps_the_prompt() -> None:
    assert len(ev.writer_record(_result(ddl_context="x" * (ev.MAX_PROMPT_CHARS + 10)))["prompt"]) == ev.MAX_PROMPT_CHARS


def test_the_writer_is_recorded_per_question_without_changing_its_result() -> None:
    evaluator = object.__new__(ev.Evaluator)
    evaluator._writer_seen = {}
    produced = _result()

    class Generator:
        async def generate(self, question, **kwargs):
            return produced

    generator = Generator()
    evaluator._record_writer(generator)
    assert asyncio.run(generator.generate("How many?", namespace="n")) is produced
    assert evaluator._writer_seen["How many?"]["retrieved"] == ["a", "b"]
