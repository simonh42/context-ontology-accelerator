# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from coa_gold_set.turtle_layout import split_subjects
from rdflib import Graph

pytestmark = pytest.mark.unit

HEAD = (
    "@prefix ind: <http://example.org/ns/induced#> .\n"
    "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
    "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n\n"
)


def test_one_statement_per_subject_is_fine() -> None:
    ttl = HEAD + 'ind:A a owl:Class ;\n    rdfs:label "a" ;\n    rdfs:comment "x" .\n\nind:B a owl:Class .\n'
    assert split_subjects(ttl) == []


def test_an_appended_statement_is_named_with_both_lines() -> None:
    ttl = HEAD + 'ind:A a owl:Class ;\n    rdfs:label "a" .\n\nind:B a owl:Class .\n\nind:A rdfs:comment "added" .\n'
    (split,) = split_subjects(ttl)
    assert (split.subject, split.lines) == ("ind:A", [5, 10])


def test_a_full_iri_and_its_prefixed_name_are_the_same_subject() -> None:
    ttl = HEAD + 'ind:A a owl:Class .\n<http://example.org/ns/induced#A> rdfs:label "a" .\n'
    assert [s.lines for s in split_subjects(ttl)] == [[5, 6]]


@pytest.mark.parametrize(
    "literal",
    [
        '"Ends a sentence. Then ind:A rdfs:label more. "',
        '"""Long\nstring. ind:A a owl:Class .\nstill inside"""',
        "'single quotes. ind:A .'",
        '"escaped \\" quote. ind:A ."',
        '"has # not a comment. "',
    ],
)
def test_dots_and_subjects_inside_strings_do_not_split_statements(literal: str) -> None:
    ttl = HEAD + f"ind:A a owl:Class ;\n    rdfs:comment {literal} .\n\nind:B a owl:Class .\n"
    Graph().parse(data=ttl, format="turtle")  # the fixture itself is valid Turtle
    assert split_subjects(ttl) == []


def test_comments_numbers_and_blank_nodes_are_not_statements() -> None:
    ttl = HEAD + (
        '# ind:A rdfs:label "in a comment" .\n'
        "ind:A a owl:Class ;\n"
        "    rdfs:subClassOf [ a owl:Restriction ; owl:onProperty ind:p ; owl:cardinality 1 ] ;\n"
        "    ind:weight 1.5 .\n"
        '[] rdfs:label "anon" .\n'
        '[] rdfs:label "anon again" .\n'
    )
    Graph().parse(data=ttl, format="turtle")
    assert split_subjects(ttl) == []


def test_finds_the_agents_appended_class_statements() -> None:
    """The shape of job 1d8e43ab's fixed ontology: a Classes block appended at the end."""
    classes = ["DemoJ", "PDemo", "BpxJ"]
    ttl = HEAD + "".join(f'ind:{c} a owl:Class ;\n    rdfs:label "{c.lower()}" .\n\n' for c in classes)
    ttl += "# ---------------- Classes ----------------\n\n"
    ttl += "".join(f'ind:{c} rdfs:comment "About {c}. One row per participant." .\n\n' for c in classes)
    Graph().parse(data=ttl, format="turtle")
    assert [s.subject for s in split_subjects(ttl)] == ["ind:DemoJ", "ind:PDemo", "ind:BpxJ"]
