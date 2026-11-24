# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from types import SimpleNamespace

import pytest
from coa_common.constants import VOCAB_URI
from coa_gold_set import grounding
from coa_gold_set.executors import Target
from coa_gold_set.grounding import (
    evaluate_grounding,
    find_ungrounded,
    find_unsourced,
    log_evidence,
    read_schema,
    render_grounding,
)
from rdflib import URIRef

from .fixtures import ONT, ONTOLOGY_TTL, R2RML_TTL

pytestmark = pytest.mark.unit

EVIDENCE = f"<{VOCAB_URI}evidence>"
COMMENT = "<http://www.w3.org/2000/01/rdf-schema#comment>"
TRAIN = {"q1", "q2"}


def _with(*triples: str) -> str:
    return ONTOLOGY_TTL + "\n".join(triples) + "\n"


def _schema():
    return read_schema(R2RML_TTL)


class TestSchema:
    def test_quoted_names_as_coa_induction_writes_them(self):
        quoted = R2RML_TTL.replace('rr:column "riagendr"', 'rr:column "\\"riagendr\\""')
        assert '\\"riagendr\\"' in quoted
        s = read_schema(quoted)
        assert s.tables["demo"].columns == ["riagendr"]
        assert s.terms[URIRef(f"{ONT}demo_riagendr")] == ("demo", "riagendr")

    def test_tables_columns_and_terms(self):
        s = _schema()
        assert set(s.tables) == {"demo", "bpx"}
        assert s.tables["demo"].columns == ["riagendr"]
        assert s.tables["demo"].datasource == "ds-1"
        assert s.terms[URIRef(f"{ONT}Demo")] == ("demo", None)
        assert s.terms[URIRef(f"{ONT}bpx_bpxsy1")] == ("bpx", "bpxsy1")


class TestUngrounded:
    def test_terms_from_outside_knowledge_are_flagged(self):
        found = find_ungrounded(["Demographics file DEMO_J from the NHANES survey, code SEQN."], "demo riagendr")
        assert [t for t, _ in found] == ["DEMO_J", "NHANES", "SEQN"]

    def test_terms_in_the_material_and_plain_words_pass(self):
        corpus = "table demo, column riagendr; docs say RIAGENDR codes K9"
        assert find_ungrounded(["Sex (riagendr), code K9; one row per Person. NULL means missing."], corpus) == []

    def test_sql_keywords_are_ordinary_vocabulary(self):
        assert find_ungrounded(["Use CASE WHEN riagendr = 1 THEN ... WHERE it IS NOT NULL"], "riagendr") == []

    def test_each_term_reported_once(self):
        assert len(find_ungrounded(["NHANES", "more NHANES"], "")) == 1


class TestUnsourced:
    def test_a_change_without_evidence_is_unsourced(self):
        cand = _with(f'<{ONT}Demo> {COMMENT} "One row per person." .')
        out = find_unsourced(ONTOLOGY_TTL, cand, _schema(), {}, [], TRAIN)
        assert out == [("Demo", "changed without a coa:evidence source")]

    def test_unchanged_ontology_needs_nothing(self):
        assert find_unsourced(ONTOLOGY_TTL, ONTOLOGY_TTL, _schema(), {}, [], TRAIN) == []

    def test_a_profile_that_was_run_supports_its_column(self):
        cand = _with(f'<{ONT}demo_riagendr> {COMMENT} "1 or 2" ; {EVIDENCE} "profile:demo.riagendr" .')
        log = [{"kind": "profile", "table": "demo", "columns": []}]
        assert find_unsourced(ONTOLOGY_TTL, cand, _schema(), {}, log, TRAIN) == []

    def test_a_profile_never_run_or_of_another_table_does_not(self):
        cand = _with(f'<{ONT}demo_riagendr> {COMMENT} "1 or 2" ; {EVIDENCE} "profile:bpx" .')
        never = find_unsourced(ONTOLOGY_TTL, cand, _schema(), {}, [], TRAIN)
        assert "never run" in never[0][1]
        other = find_unsourced(
            ONTOLOGY_TTL, cand, _schema(), {}, [{"kind": "profile", "table": "bpx", "columns": []}], TRAIN
        )
        assert "different table" in other[0][1]

    def test_a_doc_must_exist_and_name_the_column(self):
        cand = _with(f'<{ONT}demo_riagendr> {COMMENT} "sex" ; {EVIDENCE} "doc:demo.md" .')
        assert find_unsourced(ONTOLOGY_TTL, cand, _schema(), {"demo.md": "### riagendr\nSex"}, [], TRAIN) == []
        assert (
            "does not mention riagendr"
            in find_unsourced(ONTOLOGY_TTL, cand, _schema(), {"demo.md": "other"}, [], TRAIN)[0][1]
        )
        assert (
            "not one of the reference documents" in find_unsourced(ONTOLOGY_TTL, cand, _schema(), {}, [], TRAIN)[0][1]
        )

    def test_a_check_must_be_a_train_question_that_ran(self):
        cand = _with(f'<{ONT}Demo> {COMMENT} "people" ; {EVIDENCE} "check:q1" .')
        ran = [{"kind": "check", "qids": ["q1"]}]
        assert find_unsourced(ONTOLOGY_TTL, cand, _schema(), {}, ran, TRAIN) == []
        assert "never ran" in find_unsourced(ONTOLOGY_TTL, cand, _schema(), {}, [], TRAIN)[0][1]
        holdout = _with(f'<{ONT}Demo> {COMMENT} "people" ; {EVIDENCE} "check:h9" .')
        assert "not a train question" in find_unsourced(ONTOLOGY_TTL, holdout, _schema(), {}, ran, TRAIN)[0][1]

    def test_one_valid_citation_is_enough(self):
        cand = _with(f'<{ONT}Demo> {COMMENT} "people" ; {EVIDENCE} "doc:missing.md", "check:q1" .')
        assert find_unsourced(ONTOLOGY_TTL, cand, _schema(), {}, [{"kind": "check", "qids": ["q1"]}], TRAIN) == []


class TestEvaluate:
    def test_uses_the_harness_record(self, tmp_path):
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "demo.md").write_text("### riagendr\nSex of the person")
        log_evidence(tmp_path, {"kind": "profile", "table": "demo", "columns": ["riagendr"], "text": "K9 (3)"})
        cand = _with(
            f'<{ONT}demo_riagendr> {COMMENT} "Sex, code K9" ; {EVIDENCE} "doc:demo.md", "profile:demo.riagendr" .'
        )
        g = evaluate_grounding(tmp_path, ONTOLOGY_TTL, R2RML_TTL, cand, ["Sex, code K9"], ["How many?"], TRAIN)
        assert g.clean

    def test_rejects_and_renders(self, tmp_path):
        cand = _with(f'<{ONT}Demo> {COMMENT} "NHANES demographics" .')
        g = evaluate_grounding(tmp_path, ONTOLOGY_TTL, R2RML_TTL, cand, ["NHANES demographics"], [], TRAIN)
        assert not g.clean
        text = "\n".join(render_grounding(g))
        assert "UNGROUNDED TERMS (1)" in text and "'NHANES'" in text and "UNSOURCED CHANGES (1)" in text

    def test_evidence_literals_are_not_themselves_checked_for_terms(self, tmp_path):
        log_evidence(tmp_path, {"kind": "profile", "table": "demo", "columns": [], "text": ""})
        cand = _with(f'<{ONT}Demo> {COMMENT} "people" ; {EVIDENCE} "profile:demo" .')
        g = evaluate_grounding(tmp_path, ONTOLOGY_TTL, R2RML_TTL, cand, ["people", "profile:demo"], [], TRAIN)
        assert g.clean


class _FakeExecutor:
    def __init__(self):
        self.sql: list[str] = []

    async def execute(self, sql, **kw):  # noqa: ANN001, ANN003
        self.sql.append(sql)
        if sql.startswith("SELECT count(*) AS n"):
            rows = [{"n": 10}]
        elif "count(DISTINCT" in sql:
            rows = [{"present": 8, "distinct_values": 2, "min_value": 1, "max_value": 2}]
        elif "GROUP BY" in sql:
            rows = [{"value": 1, "n": 5}, {"value": 2, "n": 3}]
        else:
            rows = [{"riagendr": 1}]
        return SimpleNamespace(rows=rows)


class TestProfile:
    TARGET = Target.model_validate(
        {"executor": {"type": "rds-data", "cluster_arn": "c", "secret_arn": "s", "database": "d"}}
    )

    def test_profiles_mapped_columns(self, monkeypatch):
        fake = _FakeExecutor()
        monkeypatch.setattr(grounding, "build_executor", lambda t: fake)
        text = grounding.profile(self.TARGET, _schema(), "demo")
        assert "rows: 10" in text
        assert "- riagendr: nulls 2, distinct 2, min 1, max 2" in text
        assert "values: 1 (5), 2 (3)" in text
        assert "sample rows:" in text
        assert all(s.endswith('FROM "demo"') or 'FROM "demo" ' in s for s in fake.sql)

    @pytest.mark.parametrize(("table", "cols"), [("orders", None), ("demo", ["nope"]), ("demo", ['x" OR 1=1'])])
    def test_refuses_anything_not_mapped(self, monkeypatch, table, cols):
        monkeypatch.setattr(grounding, "build_executor", lambda t: _FakeExecutor())
        with pytest.raises(ValueError):
            grounding.profile(self.TARGET, _schema(), table, cols)

    def test_log_round_trip(self, tmp_path):
        log_evidence(tmp_path, {"kind": "check", "qids": ["q1"], "text": "row"})
        assert json.loads((tmp_path / "evidence.jsonl").read_text())["qids"] == ["q1"]
