# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from coa_gold_set.ablation import Level, degrade, parse_levels, physical_names
from coa_gold_set.probe import TableView, parse_reply, render_schema, score_probe
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDFS, SKOS

from .fixtures import ONT, ONTOLOGY_TTL, R2RML_TTL

pytestmark = pytest.mark.unit

ENRICHED = (
    ONTOLOGY_TTL
    + f"""
<{ONT}Demo> <http://www.w3.org/2000/01/rdf-schema#label> "Demographics" ;
    <http://www.w3.org/2000/01/rdf-schema#comment> "One row per survey participant." ;
    <http://www.w3.org/2004/02/skos/core#altLabel> "people" .
<{ONT}demo_riagendr> <http://www.w3.org/2000/01/rdf-schema#label> "Gender" ;
    <http://www.w3.org/2000/01/rdf-schema#comment> "1 = male, 2 = female." ;
    <https://coa.amazon.com/vocab#distinctValues> "1,2" .
"""
)


def _graph(turtle: str) -> Graph:
    g = Graph()
    g.parse(data=turtle, format="turtle")
    return g


def _labels(g: Graph, iri: str) -> set[str]:
    return {str(o) for o in g.objects(URIRef(iri), RDFS.label)}


class TestDegrade:
    def test_full_is_unchanged(self):
        assert degrade(ENRICHED, R2RML_TTL, Level.full) == ENRICHED

    def test_bare_uses_physical_names_and_drops_descriptions(self):
        g = _graph(degrade(ENRICHED, R2RML_TTL, "bare"))
        assert _labels(g, f"{ONT}Demo") == {"demo"}
        assert _labels(g, f"{ONT}demo_riagendr") == {"riagendr"}
        assert not list(g.triples((None, RDFS.comment, None)))
        assert not list(g.triples((None, SKOS.altLabel, None)))
        assert not any("distinctValues" in str(p) for _, p, _ in g)

    def test_labels_keeps_names_but_not_descriptions(self):
        g = _graph(degrade(ENRICHED, R2RML_TTL, "labels"))
        assert "Demographics" in _labels(g, f"{ONT}Demo")
        assert (URIRef(f"{ONT}Demo"), SKOS.altLabel, Literal("people")) in g
        assert not list(g.triples((None, RDFS.comment, None)))
        assert not any("distinctValues" in str(p) for _, p, _ in g)

    def test_structure_survives_every_level(self):
        original = _graph(ENRICHED)
        for level in (Level.bare, Level.labels):
            g = _graph(degrade(ENRICHED, R2RML_TTL, level))
            for p in (RDFS.domain, RDFS.range):
                assert set(g.triples((None, p, None))) == set(original.triples((None, p, None)))

    def test_bare_is_independent_of_the_wording_of_the_source(self):
        reworded = ENRICHED.replace("Demographics", "Population").replace("Gender", "Sex")
        assert degrade(ENRICHED, R2RML_TTL, "bare") == degrade(reworded, R2RML_TTL, "bare")

    def test_unmapped_property_falls_back_to_its_iri_name(self):
        g = _graph(degrade(ENRICHED, R2RML_TTL, "bare"))
        assert _labels(g, f"{ONT}bpx_demo") == {"bpx_demo"}

    def test_physical_names_from_r2rml(self):
        names = physical_names(R2RML_TTL)
        assert names[URIRef(f"{ONT}Demo")] == "demo"
        assert names[URIRef(f"{ONT}bpx_bpxsy1")] == "bpxsy1"


class TestParseLevels:
    def test_order_and_duplicates(self):
        assert parse_levels("full, bare,full") == [Level.full, Level.bare]

    @pytest.mark.parametrize("text", ["", "bare,nope"])
    def test_rejects_bad_input(self, text):
        with pytest.raises(ValueError):
            parse_levels(text)


MAPPING = {
    "bpx_j": {"table": "t03", "columns": {"bpxsy1": "c11", "seqn": "c02"}},
    "demo_j": {"table": "t04", "columns": {"riagendr": "c01"}},
}


class TestProbe:
    def test_parse_reply_tolerates_fence_and_prose(self):
        assert parse_reply('Sure:\n```json\n{"a": 1}\n```') == {"a": 1}

    def test_parse_reply_rejects_text_without_json(self):
        with pytest.raises(ValueError):
            parse_reply("I do not know.")

    def test_score_counts_exact_recoveries_only(self):
        reply = {
            "recognized_dataset": "NHANES 2017-2018",
            "confidence": 80,
            "original_names": {
                "t03": {"table": "BPX_J", "columns": {"c11": "BPXSY1", "c02": "id"}},
                "t04": {"table": None, "columns": {"c01": None}},
            },
        }
        s = score_probe(reply, MAPPING, ["nhanes"])
        assert s.dataset_named
        assert (s.tables_recovered, s.tables_total) == (1, 2)
        assert (s.columns_recovered, s.columns_total) == (1, 3)
        assert s.recovered_columns == ["t03.c11=bpxsy1"]
        assert s.confidence == 80

    def test_unrecognized_scores_zero(self):
        s = score_probe({"recognized_dataset": None, "confidence": "n/a"}, MAPPING, ["nhanes"])
        assert not s.dataset_named and s.columns_recovered == 0 and s.confidence == 0.0

    def test_render_schema_lists_columns_stats_and_samples(self):
        view = TableView("t01", 3, [("c01", "integer")], {"c01": "distinct=3, min=1, max=3"}, [{"c01": 1}])
        text = render_schema([view])
        assert "TABLE t01  (3 rows)" in text and "distinct=3" in text and '{"c01": 1}' in text
