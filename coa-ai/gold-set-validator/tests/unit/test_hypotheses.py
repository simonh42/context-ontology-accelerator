# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from types import SimpleNamespace

import pytest
from coa_gold_set import checker
from coa_gold_set import hypotheses as hyp
from rdflib import URIRef

from .fixtures import ONT, ONTOLOGY_TTL, R2RML_TTL

pytestmark = pytest.mark.unit

INDEX = {
    "tables": {
        "demo": {
            "rows": 9254,
            "columns": {
                "sex": {"present": 9254, "distinct": 2, "mean": 1.5, "values": [["2", 4697], ["1", 4557]]},
                "bp": {"present": 7000, "distinct": 120, "mean": 121.83},
            },
        },
        "quest": {
            "rows": 6161,
            "columns": {"told": {"present": 6161, "distinct": 3, "mean": 1.6, "values": [["C0", 4014], ["L1", 2137]]}},
        },
    }
}


class TestFind:
    def test_value_count_comes_first(self):
        kinds = [(m.kind, m.table, m.where) for m in hyp.find(INDEX, 2137)]
        assert kinds == [("value count", "quest", "told = L1")]

    def test_row_count_mean_and_share(self):
        assert [(m.kind, m.table) for m in hyp.find(INDEX, 9254)] == [("rows", "demo")]
        assert [(m.kind, m.column) for m in hyp.find(INDEX, 121.8)] == [("mean", "bp")]
        share = [(m.kind, m.where) for m in hyp.find(INDEX, 34.7)]
        assert share == [("value share %", "told = L1")]

    def test_table_filter_and_no_match(self):
        assert hyp.find(INDEX, 2137, "demo") == []
        assert "no single column" in hyp.render_find(5, [])
        assert "Counts below 20" in hyp.render_find(5, [])

    def test_parse_number(self):
        assert hyp.parse_number("15,560") == 15560
        with pytest.raises(ValueError):
            hyp.parse_number("nan")


# A table with a code (sex), a ranged numeric (age, 10 distinct values) and a code (told).
COMBO = {
    "tables": {
        "p": {
            "rows": 100,
            "columns": {
                "sex": {"present": 100, "distinct": 2, "mean": 1.5},
                "told": {"present": 100, "distinct": 2, "mean": 1.7},
                "age": {"present": 100, "distinct": 13, "mean": 40.0},
                "sbp": {"present": 90, "distinct": 80, "mean": 120.0},
            },
            "pairs": [
                ["sex", "told", [["1", "1", 21], ["1", "2", 29], ["2", "1", 9], ["2", "2", 41]]],
                # age 10..70 in steps of 5, two codes of told
                [
                    "told",
                    "age",
                    [["1", str(a), 3 if a >= 20 else 0] for a in range(10, 75, 5)]
                    + [["2", str(a), 4] for a in range(10, 75, 5)],
                ],
            ],
            "means": [["sex", [["1", {"sbp": 126.7}], ["2", {"sbp": 121.8}]]]],
        }
    }
}


class TestCombinations:
    def test_two_codes_rank_before_thresholds(self):
        found = [(m.kind, m.where) for m in hyp.find(COMBO, 21)]
        assert found[0] == ("two codes", "sex = 1 AND told = 1")
        assert {k for k, _ in found[1:]} == {"code and threshold"}

    def test_share_among_a_code(self, monkeypatch):
        monkeypatch.setattr(hyp, "MIN_SHARE_BASE", 0)
        assert ("share among code", "told = 1 AMONG sex = 1") in [(m.kind, m.where) for m in hyp.find(COMBO, 42.0)]

    def test_code_above_a_threshold(self):
        # told = 1 and age >= 20: 3 people at each of 11 ages from 20 to 70
        found = [(m.kind, m.where) for m in hyp.find(COMBO, 33)]
        assert ("code and threshold", "told = 1 AND age >= 20") in found

    def test_mean_for_a_code(self):
        assert [(m.kind, m.where) for m in hyp.find(COMBO, 121.8)] == [("mean for code", "avg(sbp) WHERE sex = 2")]

    def test_small_counts_skip_combinations(self):
        assert all(m.kind not in ("two codes", "code and threshold") for m in hyp.find(COMBO, 9))

    def test_render_counts_combinations(self):
        text = hyp.render_find(21, hyp.find(COMBO, 21))
        assert "3 of them combinations" in text
        assert text.splitlines()[1] == "- two codes: p WHERE sex = 1 AND told = 1 -> 21 (of 30 with told = 1)"

    def test_many_decimal_combinations_are_left_out(self):
        many = [hyp.Match("mean for code", "p", f"avg(x) WHERE c = {i}", 31.7, "") for i in range(6)]
        text = hyp.render_find(31.7, many)
        assert "6 combination" in text and "left out" in text and "query.sql" in text
        assert "avg(x)" in hyp.render_find(31.7, many[:5])


class TestChangedSubjects:
    def test_changed_subjects(self):
        after = ONTOLOGY_TTL + f'<{ONT}Demo> <http://www.w3.org/2000/01/rdf-schema#comment> "people" .\n'
        assert hyp.changed_subjects(ONTOLOGY_TTL, after) == {URIRef(f"{ONT}Demo")}


class TestReport:
    def test_log_as_markdown(self):
        entries = [
            {"hypothesis": "H1", "outcome": "kept", "gained": ["q2"], "lost": [], "note": "a | b"},
            {"hypothesis": "H2", "outcome": "rolled back", "gained": [], "lost": ["q1"], "note": ""},
        ]
        md = hyp.render_log(entries)
        assert "| H1 | kept | q2 | - | a / b |" in md and "1 of 2 hypotheses kept." in md
        assert hyp.render_log([]) == "No hypotheses were tried.\n"


def test_find_command_uses_the_cached_index(tmp_path, monkeypatch, capsys):
    (tmp_path / "original").mkdir()
    (tmp_path / "original" / "r2rml.ttl").write_text(R2RML_TTL)
    target = {"executor": {"type": "rds-data", "cluster_arn": "c", "secret_arn": "s", "database": "d"}}
    (tmp_path / "config.json").write_text(json.dumps({"target": target}))
    (tmp_path / "train.json").write_text("[]")
    (tmp_path / hyp.INDEX_FILE).write_text(json.dumps(INDEX))
    monkeypatch.setattr(hyp, "build_value_index", lambda *a: SimpleNamespace())  # must not be called
    checker.run_find(tmp_path, "2137", None)
    assert "value count: quest WHERE told = L1 -> 2137" in capsys.readouterr().out
    checker.run_find(tmp_path, "2137", "nope")
    assert "FIND REFUSED" in capsys.readouterr().out


def test_each_try_is_filed_under_the_run_in_progress(tmp_path):
    hyp.set_session(tmp_path, 3)
    d = hyp.Decision("H1", "note", ["q1"], [], ["q1"], [], True)
    hyp.record(tmp_path, d, {"train_passed_after": 1})
    entry = hyp.read_log(tmp_path)[0]
    assert entry["session"] == 3 and entry["at"].startswith("20")
