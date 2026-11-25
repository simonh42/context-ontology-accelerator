# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from coa_gold_set.diff import diff_turtle, find_leaks
from coa_gold_set.gold_set import GoldQuestion

from .fixtures import ONT, ONTOLOGY_TTL

pytestmark = pytest.mark.unit

QUESTIONS = [
    GoldQuestion(id="q2", question="How many people are in the 2017-March 2020 data?", answer=15560, match="number"),
    GoldQuestion(id="q5", question="How many refused?", answer=12, match="number"),
    GoldQuestion(id="q3", question="Mean by sex", answer=[["female", 121.5]], match="rows", tolerance=0.1),
]


def _with_comment(text: str) -> str:
    return ONTOLOGY_TTL + f'<{ONT}Demo> <http://www.w3.org/2000/01/rdf-schema#comment> "{text}" .\n'


class TestDiff:
    def test_added_and_removed_triples(self):
        d = diff_turtle(ONTOLOGY_TTL, _with_comment("Demographics, one row per participant."))
        assert len(d.added) == 1 and not d.removed
        assert d.added_literals == ["Demographics, one row per participant."]

    def test_unchanged(self):
        d = diff_turtle(ONTOLOGY_TTL, ONTOLOGY_TTL)
        assert not d.added and not d.removed


class TestLeaks:
    def test_answer_value_is_a_leak_even_with_separators(self):
        leaks = find_leaks(["There are 15,560 participants."], QUESTIONS)
        assert [(lk.qid, lk.kind) for lk in leaks] == [("q2", "answer")]

    def test_decimal_answer_is_a_leak(self):
        assert [lk.qid for lk in find_leaks(["Women average 121.5 mmHg."], QUESTIONS)] == ["q3"]

    def test_short_numbers_and_single_words_are_not_checked(self):
        assert find_leaks(["Code 12 means female; 7 = refused."], QUESTIONS) == []

    def test_numbers_inside_other_numbers_are_not_leaks(self):
        assert find_leaks(["IDs run from 109263 to 124822; 155600 is unrelated."], QUESTIONS) == []

    def test_question_wording_is_a_leak(self):
        leaks = find_leaks(["Answers: how many people are in the 2017-March 2020 data."], QUESTIONS)
        assert ("q2", "question") in [(lk.qid, lk.kind) for lk in leaks]

    def test_general_description_is_clean(self):
        text = "Pre-pandemic release: 2017-2018 participants again, with reassigned seqn, plus 2019-March 2020."
        assert find_leaks([text], QUESTIONS) == []


class TestKnownVocabulary:
    PHRASE = "people told they have both high blood pressure and high cholesterol"
    Q = GoldQuestion(id="q9", question="How many people have been told they have both high blood pressure?", answer=5)

    def test_question_words_copied_from_the_documents_are_not_a_leak(self):
        doc = "Awareness of people told they have both high blood pressure and high cholesterol."
        assert find_leaks([self.PHRASE], [self.Q], known_text=doc) == []

    def test_the_same_words_are_a_leak_when_the_agent_had_no_source_for_them(self):
        assert [lk.kind for lk in find_leaks([self.PHRASE], [self.Q])] == ["question"]


class TestSharedPhrases:
    QS = [
        GoldQuestion(id="a", question="How many people were told they have high blood pressure?", answer=2137),
        GoldQuestion(
            id="b", question="What share of adults have been told they have high blood pressure?", answer=31.7
        ),
        GoldQuestion(id="c", question="How many participants took the interview in an Asian language?", answer=1000),
    ]

    def test_a_phrase_several_questions_share_is_vocabulary(self):
        text = "1 = yes, ever told they have high blood pressure"
        assert find_leaks([text], self.QS) == []

    def test_one_questions_own_wording_is_still_a_leak(self):
        leaks = find_leaks(["Counts who took the interview in an Asian language."], self.QS)
        assert [(lk.qid, lk.kind) for lk in leaks] == [("c", "question")]

    def test_answers_are_still_checked_inside_a_shared_phrase(self):
        leaks = find_leaks(["told they have high blood pressure (2137 people)"], self.QS)
        assert [(lk.qid, lk.kind) for lk in leaks] == [("a", "answer")]
