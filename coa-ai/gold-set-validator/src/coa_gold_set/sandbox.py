# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An in-memory stand-in for the stores an accepted proposal is loaded into.

Accepting a proposal runs ``coa_ontology.catalog.ingest.ingest_ontology`` against
Neptune (the T-Box) and OpenSearch (the class embeddings the SQL writer retrieves
from). This module runs that SAME function against in-memory replacements, so a
candidate ontology is projected exactly as an accept would project it: the same
trust-marker stripping, the same ``coa:isMapped`` markers derived from the R2RML,
the same class documents and embeddings. Only the transports are replaced:

- Neptune's SPARQL query / update and Graph Store Protocol calls go to an rdflib
  :class:`~rdflib.Dataset` (the store class itself is the production
  ``NeptuneDBGraphStore``);
- the DynamoDB ontology registry is a no-op;
- OpenSearch is a list of documents searched by cosine similarity.

The serve side then reads the same Dataset through :class:`LocalGraphClient` and
the same documents through :class:`LocalVectorClient`.

Embeddings are real (Bedrock) and cached by text, so re-checking a candidate
only embeds the class documents its edit changed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from coa_common.constants import StructuredBackend
from rdflib import Dataset, URIRef
from rdflib.query import Result

GRAPH_URI_BASE = "https://ontology-workbench.local"
SANDBOX_NAMESPACE = "gold-set-sandbox"


# ── Embedding cache ────────────────────────────────────────────────────


class EmbeddingCache:
    """Text → vector cache persisted as JSON Lines, keyed by model and text hash."""

    def __init__(self, path: Path | None = None) -> None:
        """Load the cache file when it exists; ``None`` keeps the cache in memory only."""
        self._path = path
        self._lock = threading.Lock()
        self._vectors: dict[str, list[float]] = {}
        if path and path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    entry = json.loads(line)
                    self._vectors[entry["k"]] = entry["v"]

    @staticmethod
    def key(model_id: str, text: str) -> str:
        """The cache key of one text under one embedding model."""
        return hashlib.sha256(f"{model_id}\0{text}".encode()).hexdigest()

    def get(self, model_id: str, text: str) -> list[float] | None:
        """A cached vector, or None."""
        return self._vectors.get(self.key(model_id, text))

    def put(self, model_id: str, text: str, vector: list[float]) -> None:
        """Cache a vector (and append it to the cache file)."""
        k = self.key(model_id, text)
        with self._lock:
            if k in self._vectors:
                return
            self._vectors[k] = vector
            if self._path:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"k": k, "v": vector}) + "\n")


@contextlib.contextmanager
def cached_ingest_embeddings(cache: EmbeddingCache) -> Iterator[None]:
    """Route ingest's Bedrock document embeddings through ``cache``."""
    from coa_ontology import bedrock_embeddings

    original = bedrock_embeddings.BedrockEmbeddingClient

    class _Cached(original):  # type: ignore[misc, valid-type]
        def embed_texts(self, texts: list[str]) -> list[list[float]]:
            out: list[list[float] | None] = [cache.get(self.model_id, t) for t in texts]
            missing = [i for i, v in enumerate(out) if v is None]
            if missing:
                fresh = super().embed_texts([texts[i] for i in missing])
                for i, vec in zip(missing, fresh, strict=True):
                    cache.put(self.model_id, texts[i], vec)
                    out[i] = vec
            return [v for v in out if v is not None]

    bedrock_embeddings.BedrockEmbeddingClient = _Cached  # type: ignore[misc]  # deliberate patch for the run
    try:
        yield
    finally:
        bedrock_embeddings.BedrockEmbeddingClient = original  # type: ignore[misc]


# ── Graph: the Neptune transports, served by an rdflib Dataset ─────────


def _result_to_json(result: Result) -> dict[str, Any]:
    """An rdflib query result in SPARQL 1.1 JSON results form (what Neptune returns)."""
    if result.type == "ASK":
        return {"head": {}, "boolean": bool(result.askAnswer)}
    if result.type != "SELECT":
        raise ValueError(f"unsupported query form {result.type}")
    return json.loads(result.serialize(format="json") or b"{}")


class LocalNeptune:
    """The rdflib Dataset behind both the ingest-side store and the serve-side client."""

    def __init__(self) -> None:
        """Start with an empty dataset."""
        self.dataset = Dataset()
        self._lock = threading.RLock()

    def query_json(self, sparql: str) -> dict[str, Any]:
        """Run a SPARQL query; returns SPARQL JSON results."""
        with self._lock:
            return _result_to_json(self.dataset.query(sparql))

    def update(self, sparql: str) -> None:
        """Run a SPARQL update."""
        with self._lock:
            self.dataset.update(sparql)

    def post_turtle(self, graph_uri: str, turtle: str) -> dict[str, Any]:
        """GSP POST: merge Turtle into a named graph."""
        with self._lock:
            target = self.dataset.default_graph if graph_uri == "default" else self.dataset.graph(URIRef(graph_uri))
            target.parse(data=turtle, format="turtle")
        return {"graph_uri": graph_uri, "bytes_loaded": len(turtle.encode()), "status": "ok"}

    def get_turtle(self, graph_uri: str) -> str | None:
        """GSP GET: a named graph as Turtle, or None when it holds nothing."""
        with self._lock:
            g = self.dataset.graph(URIRef(graph_uri))
            return g.serialize(format="turtle") if len(g) else None

    def graph_names(self) -> list[str]:
        """The named graphs that hold triples."""
        return sorted(str(g.identifier) for g in self.dataset.graphs() if len(g) and isinstance(g.identifier, URIRef))


@contextlib.contextmanager
def patched_neptune(neptune: LocalNeptune) -> Iterator[None]:
    """Point ``NeptuneDBGraphStore``'s transports at ``neptune``."""
    from coa_ontology.stores import neptune_db_graph as ndb

    saved = {
        name: getattr(ndb, name)
        for name in ("_sparql_query", "_sparql_update", "_gsp_post_turtle", "_gsp_get_turtle", "NDB_ENDPOINT")
    }
    ndb._sparql_query = neptune.query_json  # type: ignore[assignment]  # transports patched for the run
    ndb._sparql_update = neptune.update  # type: ignore[assignment]
    ndb._gsp_post_turtle = neptune.post_turtle
    ndb._gsp_get_turtle = neptune.get_turtle
    ndb.NDB_ENDPOINT = "sandbox://local"
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(ndb, name, value)


# ── Registry: DynamoDB writes made by ingest, discarded ────────────────


def _registry_stub() -> SimpleNamespace:
    def _row(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"status": "active"}

    return SimpleNamespace(
        get_ontology_registry=lambda *a, **k: None,
        put_namespace_meta=lambda *a, **k: None,
        extend_ontology_registry=_row,
        put_ontology_registry=_row,
    )


@contextlib.contextmanager
def patched_registry() -> Iterator[None]:
    """Replace ingest's DynamoDB registry module for the duration."""
    from coa_ontology.catalog import ingest

    saved = ingest.dynamo_store
    ingest.dynamo_store = _registry_stub()  # type: ignore[assignment]  # registry stubbed for the run
    try:
        yield
    finally:
        ingest.dynamo_store = saved


# ── Vectors: the class documents ingest writes, searched in memory ─────


@dataclass
class LocalVectorStore:
    """Ingest-side vector store: keeps the documents ``_accumulate_embeddings`` writes."""

    docs: list[dict[str, Any]] = field(default_factory=list)

    def store_embeddings_batch(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep every document; return them as acknowledged."""
        self.docs.extend(items)
        return items

    def delete_embeddings_for_entities(self, entity_uris, ontology_id, namespace=None) -> int:  # noqa: ANN001
        """Drop documents of the given entities."""
        uris = set(entity_uris)
        before = len(self.docs)
        self.docs = [d for d in self.docs if d.get("entity_uri") not in uris]
        return before - len(self.docs)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class LocalVectorClient:
    """Serve-side ``VectorClient`` over :class:`LocalVectorStore` documents.

    Applies the same filters ``OpenSearchVectorClient.search`` pushes into the
    k-NN query, and shapes hits with the same metadata keys.
    """

    def __init__(self, store: LocalVectorStore) -> None:
        """Search ``store``'s documents."""
        self._store = store

    async def search(
        self,
        query_vector: list[float],
        *,
        namespace: str = "",
        top_k: int = 5,
        index: str | None = None,
        entity_type: str | None = None,
        require_mapped: bool = False,
        ontology_ids: list[str] | None = None,
        query_backend: StructuredBackend | None = None,
    ) -> list[Any]:
        """Top-``top_k`` documents by cosine similarity within the filtered subset."""
        from coa_serve.clients.base import VectorHit

        def keep(doc: dict[str, Any]) -> bool:
            if namespace and doc.get("namespace") not in ("", namespace):
                return False
            if entity_type and doc.get("entity_type") != entity_type:
                return False
            if require_mapped and not doc.get("data_source_id"):
                return False
            if ontology_ids and doc.get("ontology_id") not in ontology_ids:
                return False
            if query_backend is not None:
                is_graph = doc.get("query_backend") == StructuredBackend.RDF_SPARQL.value
                if is_graph != (query_backend is StructuredBackend.RDF_SPARQL):
                    return False
            return True

        scored = sorted(
            ((_cosine(query_vector, d["vector"]), i, d) for i, d in enumerate(self._store.docs) if keep(d)),
            key=lambda t: (-t[0], t[1]),
        )[:top_k]
        return [
            VectorHit(
                id=f"doc-{i}",
                text=d.get("text", ""),
                score=s,
                metadata={
                    "source_doc": "",
                    "source_doc_name": "",
                    "chunk_index": None,
                    "namespace": d.get("namespace", ""),
                    "uri": d.get("entity_uri", ""),
                    "type": d.get("entity_type", ""),
                    "label": d.get("text", ""),
                    "description": "",
                    "entity_type": d.get("entity_type", ""),
                    "entity_uri": d.get("entity_uri", ""),
                    "data_source_id": d.get("data_source_id", ""),
                    "query_backend": d.get("query_backend", ""),
                    "context_text": d.get("context_text", ""),
                },
            )
            for s, i, d in scored
        ]

    async def health_check(self) -> dict[str, Any]:
        """Always healthy."""
        return {"status": "healthy", "documents": len(self._store.docs)}


class LocalGraphClient:
    """Serve-side ``GraphClient`` over the :class:`LocalNeptune` Dataset."""

    def __init__(self, neptune: LocalNeptune) -> None:
        """Read ``neptune``'s dataset."""
        self._neptune = neptune

    async def query(self, sparql: str, *, max_results: int = 10_000) -> list[dict[str, Any]]:
        """Flat ``{var: value}`` rows, as ``NeptuneGraphClient.query`` returns them."""
        data = self._neptune.query_json(sparql)
        rows = data.get("results", {}).get("bindings", [])[:max_results]
        return [{k: v.get("value", "") for k, v in row.items()} for row in rows]

    async def ask(self, sparql: str) -> bool:
        """An ASK query's answer."""
        return bool(self._neptune.query_json(sparql).get("boolean", False))

    async def health_check(self) -> dict[str, Any]:
        """Always healthy."""
        return {"status": "healthy"}


# ── Loading a candidate ────────────────────────────────────────────────


@dataclass
class Sandbox:
    """A candidate ontology projected as an accept would project it."""

    neptune: LocalNeptune
    vectors: LocalVectorStore
    namespace: str
    ontology_id: str
    ingest_result: dict[str, Any]

    @property
    def graph_uri_template(self) -> str:
        """The serve-side ``GRAPH_URI_TEMPLATE`` that addresses this sandbox's graphs."""
        return f"{GRAPH_URI_BASE}/{{namespace}}"

    @property
    def mapped_class_count(self) -> int:
        """How many class documents carry a ``data_source_id`` (Tier-2 answerable)."""
        return sum(1 for d in self.vectors.docs if d.get("entity_type") == "class" and d.get("data_source_id"))


def load_candidate(
    ontology_turtle: str,
    r2rml_turtle: str,
    *,
    ontology_id: str,
    cache: EmbeddingCache,
    namespace: str = SANDBOX_NAMESPACE,
) -> Sandbox:
    """Run the production accept-time ingest of a candidate into fresh in-memory stores."""
    import os

    from coa_ontology.catalog.ingest import IngestMetadata, ingest_ontology
    from coa_ontology.stores.neptune_db_graph import NeptuneDBGraphStore

    os.environ.setdefault("NDB_GRAPH_URI_BASE", GRAPH_URI_BASE)
    neptune = LocalNeptune()
    vectors = LocalVectorStore()
    with patched_neptune(neptune), patched_registry(), cached_ingest_embeddings(cache):
        graph_store = NeptuneDBGraphStore(namespace=namespace)
        result = ingest_ontology(
            graph_store=graph_store,
            vector_store=vectors,  # type: ignore[arg-type]  # duck-typed in-memory store
            content=ontology_turtle,
            namespace=namespace,
            validate=False,
            allow_append=True,
            source_proposal_id="gold-set-candidate",
            r2rml_content=r2rml_turtle,
            metadata=IngestMetadata(
                ontology_id=ontology_id,
                title="Gold set candidate",
                ontology_type="induced",
                format="turtle",
                domain_tags=["induced"],
                source="gold-set-sandbox",
            ),
        )
    embeddings = result.get("embeddings") or {}
    if embeddings.get("status") == "error":
        raise RuntimeError(f"embedding the candidate failed: {embeddings.get('error')}")
    return Sandbox(neptune, vectors, namespace, ontology_id, result)
