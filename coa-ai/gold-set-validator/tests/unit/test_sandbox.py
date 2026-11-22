# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The sandbox runs the production ingest; check what it projects, with fake embeddings."""

import asyncio
import hashlib

import pytest
from coa_common.constants import StructuredBackend
from coa_gold_set import sandbox as sb

from .fixtures import ONT, ONTOLOGY_TTL, R2RML_TTL

pytestmark = pytest.mark.unit


def _fake_vector(text: str) -> list[float]:
    digest = hashlib.sha256(text.encode()).digest()
    return [b / 255.0 for b in digest[:16]]


@pytest.fixture
def fake_bedrock(monkeypatch):
    from coa_ontology import bedrock_embeddings

    calls: list[int] = []

    def embed_texts(self, texts):
        calls.append(len(texts))
        return [_fake_vector(t) for t in texts]

    monkeypatch.setattr(bedrock_embeddings.BedrockEmbeddingClient, "embed_texts", embed_texts)
    return calls


@pytest.fixture
def loaded(fake_bedrock, tmp_path):
    cache = sb.EmbeddingCache(tmp_path / "cache.jsonl")
    return sb.load_candidate(ONTOLOGY_TTL, R2RML_TTL, ontology_id=ONT, cache=cache), cache, tmp_path


class TestLoadCandidate:
    def test_mapped_classes_carry_a_data_source_and_physical_table_names(self, loaded):
        sandbox, _, _ = loaded
        classes = {d["entity_uri"]: d for d in sandbox.vectors.docs if d["entity_type"] == "class"}
        assert set(classes) == {f"{ONT}Demo", f"{ONT}Bpx"}
        assert all(d["data_source_id"] == "ds-1" for d in classes.values())
        assert classes[f"{ONT}Bpx"]["text"].startswith("Table: bpx")
        assert "Relationships: bpx_demo->demo" in classes[f"{ONT}Bpx"]["text"]
        assert sandbox.mapped_class_count == 2

    def test_graph_holds_the_projection_with_is_mapped_markers(self, loaded):
        sandbox, _, _ = loaded
        names = sandbox.neptune.graph_names()
        assert names and all(n.startswith(f"{sb.GRAPH_URI_BASE}/{sb.SANDBOX_NAMESPACE}/") for n in names)
        rows = sandbox.neptune.query_json(
            "SELECT ?c WHERE { GRAPH ?g { ?c <http://coa.amazon.com/vocab/coa#isMapped> ?m } }"
        )["results"]["bindings"]
        assert {r["c"]["value"] for r in rows} == {f"{ONT}Demo", f"{ONT}Bpx"}

    def test_embeddings_are_cached(self, loaded, fake_bedrock):
        _, cache, tmp_path = loaded
        before = sum(fake_bedrock)
        sb.load_candidate(ONTOLOGY_TTL, R2RML_TTL, ontology_id=ONT, cache=sb.EmbeddingCache(tmp_path / "cache.jsonl"))
        assert sum(fake_bedrock) == before  # nothing re-embedded

    def test_stores_are_restored_afterwards(self, loaded):
        from coa_ontology import bedrock_embeddings, dynamo_store
        from coa_ontology.catalog import ingest
        from coa_ontology.stores import neptune_db_graph as ndb

        assert ndb._sparql_query.__module__ == ndb.__name__
        assert ingest.dynamo_store is dynamo_store
        assert bedrock_embeddings.BedrockEmbeddingClient.__name__ == "BedrockEmbeddingClient"


class TestServeClients:
    def test_vector_client_filters_like_opensearch(self, loaded):
        sandbox, _, _ = loaded
        client = sb.LocalVectorClient(sandbox.vectors)
        query = _fake_vector("anything")
        hits = asyncio.run(
            client.search(
                query,
                namespace=sandbox.namespace,
                top_k=10,
                entity_type="class",
                require_mapped=True,
                query_backend=StructuredBackend.SQL,
            )
        )
        assert {h.metadata["entity_uri"] for h in hits} == {f"{ONT}Demo", f"{ONT}Bpx"}
        assert all(h.metadata["data_source_id"] == "ds-1" for h in hits)
        graph_hits = asyncio.run(
            client.search(query, top_k=10, entity_type="class", query_backend=StructuredBackend.RDF_SPARQL)
        )
        assert graph_hits == []

    def test_graph_tool_walks_the_fk_edge(self, loaded, monkeypatch):
        sandbox, _, _ = loaded
        monkeypatch.setenv("GRAPH_URI_TEMPLATE", sandbox.graph_uri_template)
        from coa_serve.tier2.tools import OntologyGraphTool

        tool = OntologyGraphTool(sb.LocalGraphClient(sandbox.neptune), namespace=sandbox.namespace)
        expanded = asyncio.run(tool.expand_from([f"{ONT}Bpx"], hops=1))
        assert "demo" in str(expanded)
