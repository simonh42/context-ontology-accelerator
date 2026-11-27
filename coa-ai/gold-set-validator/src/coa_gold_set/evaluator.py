# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Answer gold questions with COA's Tier-2 NL-to-SQL path over a candidate ontology.

The candidate is projected into a :mod:`~coa_gold_set.sandbox` exactly as an accept
would project it; then the production ``NLtoSQLStrategy`` (the default first
Tier-2 strategy) answers each question: the same retrieval, the same FK-graph
expansion, the same prompts and self-correction shot, and the same SQL firewall.
The generated SQL runs read-only against the real database.

What differs from a live deployment: no Bedrock guardrail on the SQL-writer call,
no Tier 1 metrics, no Ontop/VKG strategy and no Tier 3 fallback. A question the
NL-to-SQL path cannot answer counts as unanswered.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import asdict, dataclass, field
from typing import Any

from rdflib import OWL, RDF, Graph

from .executors import Target, build_executor
from .gold_set import GoldQuestion
from .sandbox import SANDBOX_NAMESPACE, EmbeddingCache, Sandbox, load_candidate
from .scoring import Answer, Score, score

DEFAULT_CONCURRENCY = 4
# Who the checker asks as: a platform admin, so no grant restriction hides a table.
CHECKER_PROFILE = {"userId": "gold-set-checker", "globalRoles": ["platform-admin"]}


MAX_PROMPT_CHARS = 40_000
# The writer's trace steps worth showing; the rest (timings, embeddings) are noise here.
_TRACE_KEEP = ("retrieve", "graph_expand", "graph_expand_ontology", "same_name_tables", "same_name_partial")


def writer_record(result: Any) -> dict[str, Any]:
    """The part of an ``NLtoSQLResult`` that explains how the writer got its SQL."""
    steps = [
        {k: v for k, v in step.items() if k not in ("ms",)}
        for step in (getattr(result, "trace_steps", None) or [])
        if isinstance(step, dict) and step.get("step") in _TRACE_KEEP
    ]
    return {
        "retrieved": list(getattr(result, "retrieved_tables", None) or []),
        "expanded": list(getattr(result, "expanded_tables", None) or []),
        "steps": steps,
        "prompt": str(getattr(result, "ddl_context", "") or "")[:MAX_PROMPT_CHARS],
    }


@dataclass
class QuestionResult:
    """One question's answer and verdict."""

    qid: str
    question: str
    passed: bool
    reason: str
    sql: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    error: str = ""
    retrieved_tables: list[str] = field(default_factory=list)
    expanded_tables: list[str] = field(default_factory=list)
    # What the SQL writer was given and did for this question (``WriterRecord`` as a
    # dict): the retrieval order, the expansion, the prompt's schema text. Empty when
    # the writer was not reached.
    writer: dict[str, Any] = field(default_factory=dict)


@dataclass
class Finding:
    """A tier-1 validator finding (HermiT consistency, SHACL, cycles, connectivity)."""

    code: str
    severity: str
    message: str
    subject: str | None = None

    @property
    def key(self) -> str:
        """Identity used to tell a new finding from one the input already had."""
        return f"{self.code}|{self.subject or ''}"


@dataclass
class Evaluation:
    """The result of checking one candidate."""

    results: list[QuestionResult]
    findings: list[Finding]
    mapped_classes: int
    parse_error: str = ""

    @property
    def passed(self) -> list[str]:
        """Ids of the questions answered correctly."""
        return [r.qid for r in self.results if r.passed]

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable form."""
        return {
            "parse_error": self.parse_error,
            "mapped_classes": self.mapped_classes,
            "passed": self.passed,
            "results": [asdict(r) for r in self.results],
            "findings": [asdict(f) for f in self.findings],
        }


class _CachedEmbedLLM:
    """Delegates to the serve Bedrock client; caches question embeddings."""

    def __init__(self, inner: Any, cache: EmbeddingCache, model_id: str) -> None:
        self._inner = inner
        self._cache = cache
        self._model_id = model_id

    async def embed(self, text: str) -> list[float]:
        cached = self._cache.get(self._model_id, text)
        if cached is not None:
            return cached
        vector = await self._inner.embed(text)
        self._cache.put(self._model_id, text, vector)
        return vector

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def ontology_iri(turtle: str) -> str | None:
    """The ``owl:Ontology`` subject of a Turtle document."""
    g = Graph()
    g.parse(data=turtle, format="turtle")
    for s in g.subjects(RDF.type, OWL.Ontology):
        return str(s)
    return None


def tier1_findings(turtle: str) -> list[Finding]:
    """Run the accept-time blocking validators on a candidate."""
    from coa_ontology.catalog.ingest import _run_tier1_validators

    g = Graph()
    g.parse(data=turtle, format="turtle")
    return [
        Finding(code=f.code, severity=str(f.severity), message=f.message, subject=f.subject)
        for f in _run_tier1_validators(g)
        if str(f.severity) == "error"
    ]


class Evaluator:
    """Checks candidates against a target database."""

    def __init__(
        self,
        target: Target,
        cache: EmbeddingCache,
        *,
        model_id: str | None = None,
        region: str | None = None,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        """Bind the target database, embedding cache, SQL-writer model and parallelism."""
        self._target = target
        self._cache = cache
        self._model_id = model_id
        self._region = region or target.region
        self._concurrency = concurrency
        self._writer_seen: dict[str, dict[str, Any]] = {}

    def evaluate(self, ontology_turtle: str, r2rml_turtle: str, questions: list[GoldQuestion]) -> Evaluation:
        """Project the candidate, run the validators, answer every question."""
        try:
            oid = ontology_iri(ontology_turtle)
            Graph().parse(data=r2rml_turtle, format="turtle")
        except Exception as e:  # noqa: BLE001 — a broken edit is reported, not raised
            return Evaluation(results=[], findings=[], mapped_classes=0, parse_error=f"{type(e).__name__}: {e}")
        if not oid:
            return Evaluation(results=[], findings=[], mapped_classes=0, parse_error="no owl:Ontology in ontology.ttl")
        findings = tier1_findings(ontology_turtle)
        # In a deployment the executor resolves sources by the REAL namespace, so
        # the sandbox is labelled with it (its stores are still in memory only).
        sandbox = load_candidate(
            ontology_turtle,
            r2rml_turtle,
            ontology_id=oid,
            cache=self._cache,
            namespace=self._target.namespace or SANDBOX_NAMESPACE,
        )
        results = asyncio.run(self._answer_all(sandbox, questions))
        return Evaluation(results=results, findings=findings, mapped_classes=sandbox.mapped_class_count)

    async def _answer_all(self, sandbox: Sandbox, questions: list[GoldQuestion]) -> list[QuestionResult]:
        strategy = self._strategy(sandbox)
        gate = asyncio.Semaphore(self._concurrency)

        async def one(q: GoldQuestion) -> QuestionResult:
            async with gate:
                return await self._answer(strategy, sandbox.namespace, q)

        return list(await asyncio.gather(*(one(q) for q in questions)))

    def _strategy(self, sandbox: Sandbox):  # noqa: ANN202
        os.environ["GRAPH_URI_TEMPLATE"] = sandbox.graph_uri_template
        from coa_common.constants import DEFAULT_EMBED_MODEL_ID
        from coa_serve.clients.bedrock import BedrockLLMClient
        from coa_serve.tier2.nl_to_sql.sql_generator import SQLGenerator
        from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
        from coa_serve.tier2.sql_firewall import SQLFirewall

        from .sandbox import LocalGraphClient, LocalVectorClient

        # Questions are embedded as search QUERIES, documents as search documents
        # (Cohere input types differ), so the two never share a cache key.
        embed_model = os.environ.get("BEDROCK_EMBED_MODEL_ID", DEFAULT_EMBED_MODEL_ID) + "#query"
        llm = _CachedEmbedLLM(BedrockLLMClient(model_id=self._model_id, region=self._region), self._cache, embed_model)
        from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer

        generator = SQLGenerator(llm_client=llm, vector_client=LocalVectorClient(sandbox.vectors))
        self._record_writer(generator)
        executor = build_executor(self._target)
        # The real Cedar engine on the shipped seed policies, for a platform admin
        # (CHECKER_PROFILE): the check judges the ontology, not a caller's grants,
        # but every statement still goes through the same safety and Cedar checks.
        return NLtoSQLStrategy(
            sql_generator=generator,
            firewall=SQLFirewall(cedar_authorizer=RealCedarAuthorizer(allow_without_roles=True)),
            query_executor=executor,
            oss_ontology_index="",
            graph_client=LocalGraphClient(sandbox.neptune),
            sources_registry=getattr(executor, "sources_registry", None),
        )

    def _record_writer(self, generator: Any) -> None:
        """Remember, per question, what the SQL writer retrieved and was given.

        The generator's result already carries the retrieval order, the foreign-key
        expansion and the schema text of its prompt; the strategy above it drops them.
        Wrapping ``generate`` keeps them without changing what the writer does.
        """
        original = generator.generate

        async def recording(question: str, *args: Any, **kwargs: Any) -> Any:
            result = await original(question, *args, **kwargs)
            self._writer_seen[question] = writer_record(result)
            return result

        generator.generate = recording

    async def _answer(self, strategy: Any, namespace: str, q: GoldQuestion) -> QuestionResult:
        from coa_serve.tier2.strategy import StrategyContext, not_answerable_kind

        answer = Answer()
        retrieved: list[str] = []
        expanded: list[str] = []
        try:
            context = StrategyContext(profile=dict(CHECKER_PROFILE), options={})
            result = await strategy.resolve(q.question, namespace, context)
            if result is not None and not_answerable_kind(result):
                # COA's own refusal convention: one NOT_ANSWERABLE_* row. A refusal, not data.
                first = result.rows[0]
                message = next(iter(first.values())) if isinstance(first, dict) else first[0]
                answer = Answer(sql=result.sql, error=f"declined: {message}")
            elif result is not None:
                answer = Answer(
                    rows=[[row.get(c) for c in result.columns] for row in result.rows],
                    columns=list(result.columns),
                    sql=result.sql,
                )
                retrieved, expanded = list(result.retrieved_tables), list(result.expanded_tables)
            else:
                answer.error = "no SQL answer (the NL-to-SQL strategy skipped or failed)"
        except Exception as e:  # noqa: BLE001 — refusals and failures are answers too
            answer.error = f"{type(e).__name__}: {e}"
        verdict: Score = score(q, answer)
        writer = self._writer_seen.pop(q.question, {})
        return QuestionResult(
            qid=q.id,
            question=q.question,
            passed=verdict.passed,
            reason=verdict.reason,
            sql=answer.sql,
            columns=answer.columns,
            rows=answer.rows[:20],
            error=answer.error,
            retrieved_tables=retrieved,
            expanded_tables=expanded,
            writer=writer,
        )
