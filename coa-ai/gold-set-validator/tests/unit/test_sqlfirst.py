# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from types import SimpleNamespace

import pytest
from coa_gold_set import checker, sqlfirst
from coa_gold_set.gold_set import GoldQuestion
from coa_gold_set.grounding import find_unsourced, read_evidence, read_schema
from rdflib import URIRef

from .fixtures import ONT, ONTOLOGY_TTL, R2RML_TTL

pytestmark = pytest.mark.unit

SCHEMA = read_schema(R2RML_TTL)


class TestCheck:
    def test_a_select_of_mapped_tables_passes_and_reports_what_it_reads(self):
        tables, columns = sqlfirst.check_query(
            "SELECT count(*) FROM demo d JOIN bpx b ON b.seqn = d.seqn WHERE d.riagendr = 1", SCHEMA, "postgresql"
        )
        assert sorted(tables) == ["bpx", "demo"]
        assert columns == ["riagendr"]

    @pytest.mark.parametrize(
        "sql",
        [
            "DELETE FROM demo",
            "DROP TABLE demo",
            "SELECT * FROM pg_shadow",
            "SELECT * FROM orders",
            "SELECT 1",
            "",
            "SELECT * FROM demo; DELETE FROM demo",
        ],
    )
    def test_anything_else_is_refused(self, sql):
        with pytest.raises(sqlfirst.QueryRefused):
            sqlfirst.check_query(sql, SCHEMA, "postgresql")

    def test_dialect_names(self):
        assert sqlfirst.sqlglot_dialect("postgresql") == "postgres"
        assert sqlfirst.sqlglot_dialect("athena") == "trino"
        assert sqlfirst.sqlglot_dialect("unknown") == "postgres"


QUESTIONS = [
    GoldQuestion(id="q1", question="How many?", answer=2137, match="number"),
    GoldQuestion(id="q2", question="By sex?", answer=[["female", 121.8], ["male", 126.7]], match="rows", tolerance=0.1),
    GoldQuestion(id="r1", question="Unanswerable?", match="refusal"),
]


class TestMatch:
    def test_a_result_reproducing_an_answer_matches_it(self):
        assert sqlfirst.matching_answers(["n"], [[2137]], QUESTIONS) == ["q1"]
        rows = [["female", 121.83], ["male", 126.71]]
        assert sqlfirst.matching_answers(["sex", "avg"], rows, QUESTIONS) == ["q2"]

    def test_an_empty_result_never_matches_a_refusal(self):
        assert sqlfirst.matching_answers(["n"], [], QUESTIONS) == []

    def test_render(self):
        text = sqlfirst.render("S1", "SELECT count(*) FROM demo", ["n"], [[2137]], False, ["q1"])
        assert 'Cite it as "sql:S1"' in text and "MATCHES the expected answer of: q1" in text


class TestCitation:
    COMMENT = "<http://www.w3.org/2000/01/rdf-schema#comment>"
    EVIDENCE = "<http://coa.amazon.com/vocab/coa#evidence>"

    def _cand(self, cite):
        return ONTOLOGY_TTL + f'<{ONT}demo_riagendr> {self.COMMENT} "1 = told" ; {self.EVIDENCE} "{cite}" .\n'

    def test_a_query_that_used_the_column_supports_it(self):
        log = [{"kind": "sql", "id": "S1", "tables": ["demo"], "columns": ["riagendr"]}]
        assert find_unsourced(ONTOLOGY_TTL, self._cand("sql:S1"), SCHEMA, {}, log, set()) == []

    def test_a_query_never_run_or_not_using_the_column_does_not(self):
        assert "never run" in find_unsourced(ONTOLOGY_TTL, self._cand("sql:S9"), SCHEMA, {}, [], set())[0][1]
        log = [{"kind": "sql", "id": "S1", "tables": ["demo"], "columns": []}]
        out = find_unsourced(ONTOLOGY_TTL, self._cand("sql:S1"), SCHEMA, {}, log, set())
        assert "does not use column riagendr" in out[0][1]
        log = [{"kind": "sql", "id": "S1", "tables": ["bpx"], "columns": []}]
        assert "does not read demo" in find_unsourced(ONTOLOGY_TTL, self._cand("sql:S1"), SCHEMA, {}, log, set())[0][1]


class TestCommand:
    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        harness, ws = tmp_path / "h", tmp_path / "ws"
        (harness / "original").mkdir(parents=True)
        ws.mkdir()
        (harness / "original" / "r2rml.ttl").write_text(R2RML_TTL)
        target = {"executor": {"type": "rds-data", "cluster_arn": "c", "secret_arn": "s", "database": "d"}}
        (harness / "config.json").write_text(json.dumps({"target": target}))
        (harness / "train.json").write_text(json.dumps([q.model_dump(mode="json") for q in QUESTIONS]))
        self.ran: list[str] = []

        class FakeExecutor:
            async def execute(_self, sql, **kw):  # noqa: N805, ANN001, ANN003
                self.ran.append(sql)
                return SimpleNamespace(columns=["n"], rows=[{"n": 2137}], truncated=False)

        monkeypatch.setattr(sqlfirst, "build_executor", lambda t: FakeExecutor())
        return harness, ws

    def test_runs_logs_and_reports_matches(self, env, capsys):
        harness, ws = env
        (ws / "query.sql").write_text("SELECT count(*) AS n FROM demo WHERE riagendr = 1;\n")
        checker.run_sql(ws, harness)
        out = capsys.readouterr().out
        assert out.startswith("QUERY S1") and "MATCHES the expected answer of: q1" in out
        assert self.ran == ["SELECT count(*) AS n FROM demo WHERE riagendr = 1"]
        entry = read_evidence(harness)[0]
        assert (entry["kind"], entry["id"], entry["tables"], entry["columns"]) == ("sql", "S1", ["demo"], ["riagendr"])
        checker.run_sql(ws, harness)
        assert capsys.readouterr().out.startswith("QUERY S2")

    def test_refused_queries_never_run(self, env, capsys):
        harness, ws = env
        (ws / "query.sql").write_text("DELETE FROM demo")
        checker.run_sql(ws, harness)
        assert capsys.readouterr().out.startswith("SQL REFUSED") and self.ran == []
        (ws / "query.sql").unlink()
        checker.run_sql(ws, harness)
        assert "write one SELECT" in capsys.readouterr().out
        assert read_evidence(harness) == []


def test_term_iri_is_mapped():
    assert SCHEMA.terms[URIRef(f"{ONT}demo_riagendr")] == ("demo", "riagendr")
