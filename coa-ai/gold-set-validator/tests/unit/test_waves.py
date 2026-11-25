# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import json

import pytest
from coa_gold_set import checker, waves
from coa_gold_set import hypotheses as hyp
from coa_gold_set.evaluator import Evaluation, QuestionResult
from coa_gold_set.grounding import log_evidence

from .fixtures import ONT, ONTOLOGY_TTL, R2RML_TTL

pytestmark = pytest.mark.unit

COMMENT = "<http://www.w3.org/2000/01/rdf-schema#comment>"
EVIDENCE = "<http://coa.amazon.com/vocab/coa#evidence>"
TRAIN = [{"id": f"q{i}", "question": f"Question number {i}?", "answer": i, "match": "number"} for i in range(1, 6)]


def _candidate(marker: str) -> str:
    return ONTOLOGY_TTL + f'<{ONT}demo_riagendr> {COMMENT} "{marker}" ; {EVIDENCE} "check:q1" .\n'


class TestUnits:
    def test_wave_size_defaults_and_clamps(self):
        assert waves.wave_size({}) == 5
        assert waves.wave_size({"wave_size": 99}) == 10
        assert waves.wave_size({"wave_size": 0}) == 5
        assert waves.wave_size({"wave_size": "x"}) == 5

    def test_choose_the_best_valid_earliest_on_a_tie(self):
        s = [
            waves.Scored(1, "H1", 3, {}),
            waves.Scored(2, "H2", 4, {}, problems=["leak"]),
            waves.Scored(3, "H3", 3, {}),
        ]
        assert waves.choose(2, s) == 1
        assert waves.choose(2, [s[1]]) is None

    def test_outcomes(self):
        d = waves.WaveDecision(base_score=3, winner=2, best=2, confirm_score=5, confirm_base_score=3)
        assert d.outcome(waves.Scored(2, "H2", 5, {}))[0] == "kept"
        assert d.outcome(waves.Scored(1, "H1", 4, {}))[0] == "outranked"
        assert d.outcome(waves.Scored(3, "H3", 9, {}, ["x"]))[0] == "invalid"
        no_gain = waves.WaveDecision(base_score=3, winner=None, best=1)
        assert "no gain" in no_gain.outcome(waves.Scored(1, "H1", 3, {}))[1]
        unconfirmed = waves.WaveDecision(base_score=3, winner=None, best=1, confirm_score=3, confirm_base_score=3)
        assert "did not hold up" in unconfirmed.outcome(waves.Scored(1, "H1", 4, {}))[1]


class TestWave:
    """propose and wave end to end, with the evaluator replaced by a scripted one."""

    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        harness, ws = tmp_path / "h", tmp_path / "ws"
        (harness / "original").mkdir(parents=True)
        ws.mkdir()
        for d in (harness / "original", ws):
            (d / "ontology.ttl").write_text(ONTOLOGY_TTL)
            (d / "r2rml.ttl").write_text(R2RML_TTL)
        target = {"executor": {"type": "rds-data", "cluster_arn": "c", "secret_arn": "s", "database": "d"}}
        (harness / "config.json").write_text(json.dumps({"target": target, "model_id": None, "wave_size": 3}))
        (harness / "train.json").write_text(json.dumps(TRAIN))
        (harness / "baseline_findings.json").write_text("[]")
        hyp.init_accepted(harness, ONTOLOGY_TTL, R2RML_TTL, {})
        log_evidence(harness, {"kind": "check", "qids": ["q1"], "text": ""})
        # Questions passed per ontology, by marker; each scoring of an ontology takes
        # the next entry of its list (the last one repeats), to script noise.
        self.scores: dict[str, list[int]] = {"base": [2]}
        self.calls: list[str] = []

        def marker(onto: str) -> str:
            for m in self.scores:
                if f'"{m}"' in onto:
                    return m
            return "base"

        class FakeEvaluator:
            def __init__(self, *a, **k):
                pass

            def evaluate(_self, onto, r2rml, questions):  # noqa: N805
                m = marker(onto)
                n_seen = self.calls.count(m)
                self.calls.append(m)
                seq = self.scores[m]
                k = seq[min(n_seen, len(seq) - 1)]
                return Evaluation(
                    [QuestionResult(qid=q.id, question="?", passed=i < k, reason="") for i, q in enumerate(questions)],
                    [],
                    2,
                )

        monkeypatch.setattr(checker, "Evaluator", FakeEvaluator)
        return harness, ws

    def _propose(self, ws, harness, marker, capsys):
        (ws / "ontology.ttl").write_text(_candidate(marker))
        (ws / "hypothesis.md").write_text(f"hypothesis {marker}")
        checker.run_propose(ws, harness)
        return capsys.readouterr().out

    def test_propose_records_and_resets_the_workspace(self, env, capsys):
        harness, ws = env
        out = self._propose(ws, harness, "a", capsys)
        assert "CANDIDATE 1/3 of wave 1 recorded as H1" in out
        assert (ws / "ontology.ttl").read_text() == ONTOLOGY_TTL
        assert waves.candidate_files(harness, 1)[0] == _candidate("a")

    def test_propose_refuses_no_change_a_repeated_note_and_a_full_wave(self, env, capsys):
        harness, ws = env
        checker.run_propose(ws, harness)
        assert "nothing changed" in capsys.readouterr().out
        self._propose(ws, harness, "a", capsys)
        (ws / "ontology.ttl").write_text(_candidate("b"))
        (ws / "hypothesis.md").write_text("hypothesis a")
        checker.run_propose(ws, harness)
        assert "same as an earlier candidate" in capsys.readouterr().out
        self._propose(ws, harness, "b", capsys)
        self._propose(ws, harness, "c", capsys)
        assert "already has 3 candidates" in self._propose(ws, harness, "d", capsys)

    def test_an_invalid_candidate_is_logged_but_not_added(self, env, capsys):
        harness, ws = env
        (ws / "ontology.ttl").write_text(ONTOLOGY_TTL + f'<{ONT}Demo> {COMMENT} "people" .\n')
        (ws / "hypothesis.md").write_text("uncited")
        checker.run_propose(ws, harness)
        assert "INVALID" in capsys.readouterr().out
        assert waves.read_state(harness)["candidates"] == []
        assert hyp.read_log(harness)[0]["outcome"] == "invalid"

    def test_the_best_confirmed_gain_is_kept_and_the_others_outranked(self, env, capsys):
        harness, ws = env
        self.scores.update({"a": [3], "b": [4], "c": [1]})
        for m in "abc":
            self._propose(ws, harness, m, capsys)
        checker.run_wave(ws, harness)
        out = capsys.readouterr().out
        assert "WAVE 1: the current ontology answered 2/5" in out and "KEPT H2" in out
        assert hyp.accepted(harness)[0] == _candidate("b")
        assert (ws / "ontology.ttl").read_text() == _candidate("b")
        log = {e["hypothesis"]: e for e in hyp.read_log(harness)}
        assert [log[h]["outcome"] for h in ("H1", "H2", "H3")] == ["outranked", "kept", "outranked"]
        assert (log["H2"]["score"], log["H2"]["base_score"], log["H2"]["wave"]) == (4, 2, 1)
        assert log["H2"]["confirm_score"] == 4 and log["H2"]["train_passed_after"] == 4
        # every train question, for the base twice and the winner twice
        assert self.calls == ["base", "a", "b", "c", "b", "base"]
        assert waves.read_state(harness) == {"wave": 2, "candidates": []}

    def test_a_gain_that_does_not_hold_up_when_re_scored_is_not_kept(self, env, capsys):
        harness, ws = env
        self.scores.update({"a": [3, 2]})  # lucky first scoring
        self._propose(ws, harness, "a", capsys)
        checker.run_wave(ws, harness)
        out = capsys.readouterr().out
        assert "NOTHING KEPT" in out and "did not hold up" in out
        assert hyp.accepted(harness)[0] == ONTOLOGY_TTL
        assert hyp.read_log(harness)[0]["outcome"] == "rolled back"

    def test_no_gain_is_not_kept_and_not_re_scored(self, env, capsys):
        harness, ws = env
        self.scores.update({"a": [2]})
        self._propose(ws, harness, "a", capsys)
        checker.run_wave(ws, harness)
        assert "no gain" in capsys.readouterr().out
        assert self.calls == ["base", "a"]

    def test_wave_without_candidates_is_refused(self, env, capsys):
        harness, ws = env
        checker.run_wave(ws, harness)
        assert "no candidates yet" in capsys.readouterr().out
        assert self.calls == []
