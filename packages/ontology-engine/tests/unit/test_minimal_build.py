# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``minimal`` build: no AI, only source- and steward-provided metadata."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_ontology.inducer.services.data_catalog import CatalogColumn, CatalogConstraint, CatalogTable
from coa_ontology.inducer.strategies.table_to_ontology import TableToOntologyStrategy, minimal_tables
from rdflib import OWL, RDF, RDFS, SKOS, URIRef

pytestmark = pytest.mark.unit

PREFIX = "http://example.org/ns/induced#"


def _tables() -> list[CatalogTable]:
    """A parent with a source-reported PK and an AI-written description, and a child with an AI-inferred FK and PK."""
    customer = CatalogTable(
        id="db.customer",
        name="customer",
        fullyQualifiedName="db.customer",
        sourceSchema="db",
        description="AI wrote this table description",
        synonyms=["client"],
        tags=["pii"],
        generatedFields=["description", "synonyms"],
        columns=[
            CatalogColumn(name="id", dataType="INT", constraint="PRIMARY_KEY"),
            CatalogColumn(
                name="name",
                dataType="VARCHAR",
                description="Steward wrote this column description",
                glossaryTerms=["Customer name"],
                generatedFields=["glossaryTerms"],
                distinctValues=["a", "b"],
            ),
        ],
        tableConstraints=[
            CatalogConstraint(constraintType="PRIMARY_KEY", columns=["id"], relationshipType="DETERMINISTIC")
        ],
    )
    orders = CatalogTable(
        id="db.orders",
        name="orders",
        fullyQualifiedName="db.orders",
        sourceSchema="db",
        columns=[
            CatalogColumn(name="order_id", dataType="INT", constraint="PRIMARY_KEY"),
            CatalogColumn(name="customer_id", dataType="INT"),
        ],
        tableConstraints=[
            CatalogConstraint(constraintType="PRIMARY_KEY", columns=["order_id"], relationshipType="AI_INFERRED"),
            CatalogConstraint(
                constraintType="FOREIGN_KEY",
                columns=["customer_id"],
                referredColumns=["customer.id"],
                relationshipType="AI_INFERRED",
            ),
        ],
    )
    return [customer, orders]


class TestMinimalTables:
    def test_drops_generated_text_and_keeps_source_and_steward_text(self) -> None:
        customer, _ = minimal_tables(_tables())
        assert customer.description is None and customer.synonyms == []
        assert customer.tags == ["pii"]  # not marked generated: kept
        assert customer.generatedFields == []
        name = customer.columns[1]
        assert name.description == "Steward wrote this column description"
        assert name.glossaryTerms == [] and name.distinctValues == ["a", "b"]

    def test_keeps_source_keys_and_drops_ai_inferred_ones(self) -> None:
        customer, orders = minimal_tables(_tables())
        assert [c.constraintType for c in customer.tableConstraints or []] == ["PRIMARY_KEY"]
        assert customer.columns[0].constraint == "PRIMARY_KEY"
        assert orders.tableConstraints is None
        assert orders.columns[0].constraint is None  # its PK was AI-inferred

    def test_is_idempotent_and_leaves_its_input_alone(self) -> None:
        tables = _tables()
        once = minimal_tables(tables)
        assert minimal_tables(once) == once
        assert tables[0].description == "AI wrote this table description"


class TestMinimalInduce:
    def test_calls_no_model_and_makes_every_table_novel(self) -> None:
        pipeline = MagicMock()
        g, novel, matches, dropped = TableToOntologyStrategy().induce(
            tables=_tables(), ontology_uri_prefix=PREFIX, config={}, pipeline=pipeline, build="minimal"
        )
        pipeline.extract_concepts.assert_not_called()
        pipeline.embed_concepts.assert_not_called()
        pipeline.match_concepts.assert_not_called()
        assert novel == {"customer", "orders"}
        assert {m.match_type for m in matches} == {"novel"} and dropped == []
        classes = set(g.subjects(RDF.type, OWL.Class))
        assert {URIRef(PREFIX + "Customer"), URIRef(PREFIX + "Orders")} <= classes
        text = {str(o) for o in g.objects(None, RDFS.comment)} | {str(o) for o in g.objects(None, SKOS.altLabel)}
        assert not any("AI wrote" in t or t == "client" for t in text)
        assert any("Steward wrote this column description" in t for t in text)
        # No object property from the AI-inferred FK.
        assert not list(g.subjects(RDF.type, OWL.ObjectProperty))


class TestStartInduction:
    def _req(self) -> MagicMock:
        req = MagicMock()
        req.app.state.config = {}
        return req

    @pytest.mark.parametrize("strategy", ["rigor_ontology", "unstructured_lexical_graph", "bridge_to_tables"])
    def test_minimal_is_refused_for_other_strategies(self, strategy: str) -> None:
        from coa_ontology import induce_catalog
        from fastapi import HTTPException

        body = induce_catalog.WorkbenchInductionRequest(
            ontology_uri_prefix=PREFIX, strategy=strategy, build="minimal", datasource_ids=["ds-1"]
        )
        with patch.object(induce_catalog, "dynamo_store", autospec=True), pytest.raises(HTTPException) as err:
            induce_catalog.start_induction(body=body, request=self._req(), namespace="ns")
        assert err.value.status_code == 400
        assert "minimal" in err.value.detail

    def test_the_build_defaults_to_ai_and_rejects_unknown_values(self) -> None:
        from coa_ontology import induce_catalog
        from pydantic import ValidationError

        assert induce_catalog.WorkbenchInductionRequest(ontology_uri_prefix=PREFIX).build == "ai"
        with pytest.raises(ValidationError):
            induce_catalog.WorkbenchInductionRequest(ontology_uri_prefix=PREFIX, build="cheap")
