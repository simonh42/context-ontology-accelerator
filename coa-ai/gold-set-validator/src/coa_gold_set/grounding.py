# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep the agent's edits grounded in what an in-house warehouse would offer.

The agent that updates the ontology may know a public dataset from its training
(NHANES file and variable names, code meanings). A company's own warehouse is not
on the internet, so an update that relies on that memory says nothing about how
the method would do there. Three guards keep every edit traceable to the job's own material: the
schema (R2RML), the data, the reference documents, and the train questions.

``profile``     A read-only data profile the agent can run on any mapped table, so
                code meanings and units can be read from the data instead of
                recalled. Every profile it runs is logged in the harness directory.
``ungrounded``  Identifier-like terms in added text (acronyms such as ``NHANES``,
                names with digits or underscores such as ``P_BPQ``) that appear
                nowhere in that material. They can only have come from memory.
``unsourced``   Every class or property whose description, labels or values the
                agent changed must cite where it came from, with one or more
                ``coa:evidence`` literals: ``doc:<file>`` (a reference document that
                names the table or column), ``profile:<table>[.<column>]`` (a profile
                the agent actually ran), or ``check:<question id>`` (a checker result).
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from coa_common.constants import VOCAB_URI
from rdflib import RDF, RDFS, Graph, Literal, URIRef
from rdflib.namespace import SKOS

from .executors import Target, build_executor

EVIDENCE = URIRef(VOCAB_URI + "evidence")
DISTINCT_VALUES = URIRef(VOCAB_URI + "distinctValues")
EVIDENCE_LOG = "evidence.jsonl"
DOCS_DIR = "docs"

_RR = "http://www.w3.org/ns/r2rml#"
_LOGICAL_TABLE = URIRef(_RR + "logicalTable")
_TABLE_NAME = URIRef(_RR + "tableName")
_SUBJECT_MAP = URIRef(_RR + "subjectMap")
_CLASS = URIRef(_RR + "class")
_POM = URIRef(_RR + "predicateObjectMap")
_PREDICATE = URIRef(_RR + "predicate")
_OBJECT_MAP = URIRef(_RR + "objectMap")
_COLUMN = URIRef(_RR + "column")
_DATASOURCE = URIRef(VOCAB_URI + "datasourceId")

# Annotations that carry meaning to the SQL writer; changing one needs a source.
DESCRIPTIVE = {RDFS.label, RDFS.comment, SKOS.altLabel, SKOS.prefLabel, SKOS.definition, DISTINCT_VALUES}

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,127}$")
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_]*[A-Za-z0-9]")
# Upper-case words any engineer would write about any database.
GENERIC_TERMS = {
    "AND", "ANY", "AVG", "CSV", "DATE", "DESC", "FALSE", "GMT", "IDS", "IRI", "ISO", "JSON", "KEY", "MAX",
    "MIN", "NOT", "NULL", "NULLS", "OWL", "SQL", "SUM", "TRUE", "UNION", "URI", "USD", "UTC", "YES", "XSD",
    # SQL, which a description may legitimately use to say how to query a column.
    "ALL", "ASC", "BETWEEN", "BIGINT", "BOOLEAN", "CASE", "CAST", "COALESCE", "COUNT", "DISTINCT", "DOUBLE",
    "ELSE", "END", "EXISTS", "FILTER", "FLOAT", "FROM", "FULL", "GROUP", "HAVING", "INNER", "INT", "INTEGER",
    "JOIN", "LEFT", "LIKE", "LIMIT", "NULLIF", "NUMERIC", "OUTER", "OVER", "PARTITION", "PRECISION", "REAL",
    "RIGHT", "ROUND", "SELECT", "TEXT", "THEN", "USING", "VARCHAR", "WHEN", "WHERE", "WITH",
}  # fmt: skip
MAX_DISTINCT_LISTED = 30
TOP_VALUES = 10
SAMPLE_ROWS = 3
MAX_PROFILE_COLUMNS = 60


# ── Schema ──────────────────────────────────────────────────────────────


@dataclass
class Table:
    """One mapped table, as the R2RML names it."""

    name: str  # unquoted, the name the agent uses
    sql_name: str  # as written in rr:tableName (may be schema-qualified and quoted)
    datasource: str
    columns: list[str] = field(default_factory=list)


@dataclass
class Schema:
    """The mapped tables and which ontology term maps to which table or column."""

    tables: dict[str, Table]
    terms: dict[URIRef, tuple[str, str | None]]  # class -> (table, None); property -> (table, column)


def _short(table_name: str) -> str:
    return table_name.rsplit(".", 1)[-1].strip().strip('"`')


def read_schema(r2rml_turtle: str) -> Schema:
    """Tables, columns and term mappings from the R2RML."""
    g = Graph()
    g.parse(data=r2rml_turtle, format="turtle")
    tables: dict[str, Table] = {}
    terms: dict[URIRef, tuple[str, str | None]] = {}
    for tmap in set(g.subjects(_LOGICAL_TABLE, None)):
        raw = next((str(t) for lt in g.objects(tmap, _LOGICAL_TABLE) for t in g.objects(lt, _TABLE_NAME)), None)
        if not raw:
            continue
        name = _short(raw)
        table = tables.setdefault(name, Table(name, raw, str(next(g.objects(tmap, _DATASOURCE), ""))))
        for sm in g.objects(tmap, _SUBJECT_MAP):
            for cls in g.objects(sm, _CLASS):
                if isinstance(cls, URIRef):
                    terms[cls] = (name, None)
        for pom in g.objects(tmap, _POM):
            # COA's own induction writes quoted names (rr:column "\"age\""); the bare name is the column.
            cols = [str(c).strip().strip('"`') for om in g.objects(pom, _OBJECT_MAP) for c in g.objects(om, _COLUMN)]
            for pred in g.objects(pom, _PREDICATE):
                if cols and isinstance(pred, URIRef):
                    terms[pred] = (name, cols[0])
                    if cols[0] not in table.columns:
                        table.columns.append(cols[0])
    return Schema(tables, terms)


# ── Profile ─────────────────────────────────────────────────────────────


def _quote(name: str, dialect: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"unsupported identifier {name!r}")
    return f"`{name}`" if dialect.lower() in {"mysql", "databricks", "spark", "mariadb"} else f'"{name}"'


def profile(target: Target, schema: Schema, table: str, columns: list[str] | None = None) -> str:
    """A read-only profile of one mapped table: per column nulls, distinct values, range, values."""
    if table not in schema.tables:
        known = ", ".join(sorted(schema.tables))
        raise ValueError(f"unknown table {table!r}; mapped tables: {known}")
    t = schema.tables[table]
    wanted = columns or t.columns
    unknown = [c for c in wanted if c not in t.columns]
    if unknown:
        raise ValueError(f"unknown column(s) in {table}: {', '.join(unknown)}")
    wanted = wanted[:MAX_PROFILE_COLUMNS]
    executor = build_executor(target)
    dialect = target.dialect

    def run(sql: str) -> list[dict[str, Any]]:
        result = asyncio.run(
            executor.execute(
                sql, namespace=target.namespace or "", data_source_id=t.datasource, max_rows=1000, timeout_seconds=60
            )
        )
        return [dict(r) for r in result.rows]

    # The bare table name, as the chatbot's own SQL writes it: in a deployment a
    # schema-qualified reference goes through the namespace scope check, which
    # refuses a schema it cannot place.
    src = _quote(t.name, dialect)
    lines = [f"PROFILE {table}"]
    total = run(f"SELECT count(*) AS n FROM {src}")[0]["n"]
    lines.append(f"rows: {total}")
    for col in wanted:
        q = _quote(col, dialect)
        agg = run(
            f"SELECT count({q}) AS present, count(DISTINCT {q}) AS distinct_values, "
            f"min({q}) AS min_value, max({q}) AS max_value FROM {src}"
        )[0]
        distinct = int(agg["distinct_values"] or 0)
        nulls = int(total) - int(agg["present"] or 0)
        lines.append(f"- {col}: nulls {nulls}, distinct {distinct}, min {agg['min_value']!s}, max {agg['max_value']!s}")
        limit = MAX_DISTINCT_LISTED if distinct <= MAX_DISTINCT_LISTED else TOP_VALUES
        values = run(
            f"SELECT {q} AS value, count(*) AS n FROM {src} WHERE {q} IS NOT NULL "
            f"GROUP BY {q} ORDER BY count(*) DESC, {q} LIMIT {limit}"
        )
        label = "values" if distinct <= MAX_DISTINCT_LISTED else f"top {TOP_VALUES} values"
        lines.append(f"  {label}: " + ", ".join(f"{v['value']!s} ({v['n']})" for v in values))
    if not columns:
        lines.append("sample rows:")
        for row in run(f"SELECT * FROM {src} LIMIT {SAMPLE_ROWS}"):
            lines.append("  " + json.dumps(row, default=str))
    return "\n".join(lines) + "\n"


# ── Evidence log ────────────────────────────────────────────────────────


def log_evidence(harness: Path, entry: dict[str, Any]) -> None:
    """Record what the agent was shown (a profile, or a checker run's result rows)."""
    with (harness / EVIDENCE_LOG).open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "\n")


def read_evidence(harness: Path) -> list[dict[str, Any]]:
    """Every logged entry, oldest first."""
    path = harness / EVIDENCE_LOG
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def doc_texts(harness: Path) -> dict[str, str]:
    """The harness's own copy of the reference documents, by path relative to docs/."""
    root = harness / DOCS_DIR
    if not root.is_dir():
        return {}
    return {
        str(p.relative_to(root)): p.read_text(encoding="utf-8", errors="replace")
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


# ── Checks ──────────────────────────────────────────────────────────────


@dataclass
class Grounding:
    """What the guards found in one candidate."""

    ungrounded: list[tuple[str, str]] = field(default_factory=list)  # (term, literal)
    unsourced: list[tuple[str, str]] = field(default_factory=list)  # (subject, why)

    @property
    def clean(self) -> bool:
        """No term from nowhere, every change sourced."""
        return not self.ungrounded and not self.unsourced


def _tokens(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN.findall(text)}


def _identifier_like(token: str) -> bool:
    has_digit = any(c.isdigit() for c in token)
    has_alpha = any(c.isalpha() for c in token)
    if "_" in token or (has_digit and has_alpha):
        return True
    return token.isupper() and len(token) >= 3 and token not in GENERIC_TERMS


def find_ungrounded(added_literals: list[str], corpus: str) -> list[tuple[str, str]]:
    """Identifier-like terms in added text that occur nowhere in the job's own material."""
    known = _tokens(corpus)
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for lit in added_literals:
        for token in _TOKEN.findall(lit):
            key = token.lower()
            if _identifier_like(token) and key not in known and key not in seen:
                seen.add(key)
                out.append((token, lit[:160]))
    return out


def _local(iri: URIRef) -> str:
    return str(iri).rsplit("#", 1)[-1].rsplit("/", 1)[-1]


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text, re.I) is not None


def _evidence_ok(
    cite: str,
    term: tuple[str, str | None] | None,
    docs: dict[str, str],
    profiled: set[tuple[str, str | None]],
    checked: set[str],
    train_ids: set[str],
    queries: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    """None when the citation supports the term; otherwise why not."""
    queries = queries or {}
    kind, _, ref = cite.partition(":")
    ref = ref.strip()
    if kind == "doc":
        path = ref.split("#", 1)[0]
        if path not in docs:
            return f"doc:{path} is not one of the reference documents"
        if term is not None:
            table, column = term
            name = column or table
            if not _mentions(docs[path], name):
                return f"doc:{path} does not mention {name}"
        return None
    if kind == "profile":
        table, _, column = ref.partition(".")
        col = column or None
        if (table, None) not in profiled and (table, col) not in profiled:
            return f"profile:{ref} was never run"
        if term is not None:
            t_table, t_column = term
            if table != t_table or (col is not None and t_column is not None and col != t_column):
                return f"profile:{ref} is about a different table or column"
        return None
    if kind == "sql":
        entry = queries.get(ref)
        if entry is None:
            return f"sql:{ref} was never run"
        if term is not None:
            t_table, t_column = term
            if t_table not in entry["tables"]:
                return f"sql:{ref} does not read {t_table}"
            if t_column is not None and t_column not in entry["columns"]:
                return f"sql:{ref} does not use column {t_column}"
        return None
    if kind == "check":
        if ref not in train_ids:
            return f"check:{ref} is not a train question"
        if ref not in checked:
            return f"check:{ref}: the checker never ran that question"
        return None
    return f"{cite!r} is not doc:, profile:, sql: or check:"


def find_unsourced(
    original_turtle: str,
    candidate_turtle: str,
    schema: Schema,
    docs: dict[str, str],
    evidence_log: list[dict[str, Any]],
    train_ids: set[str],
) -> list[tuple[str, str]]:
    """Subjects whose descriptive annotations changed without a valid ``coa:evidence``."""
    before, after = Graph(), Graph()
    before.parse(data=original_turtle, format="turtle")
    after.parse(data=candidate_turtle, format="turtle")
    profiled: set[tuple[str, str | None]] = set()
    checked: set[str] = set()
    queries: dict[str, dict[str, Any]] = {}
    for e in evidence_log:
        if e.get("kind") == "profile":
            cols = e.get("columns") or []
            if cols:
                profiled |= {(e["table"], c) for c in cols}
            else:
                profiled.add((e["table"], None))
        elif e.get("kind") == "check":
            checked |= set(e.get("qids") or [])
        elif e.get("kind") == "sql":
            queries[str(e.get("id"))] = {"tables": e.get("tables") or [], "columns": e.get("columns") or []}

    def descriptive(g: Graph, s: URIRef) -> set[tuple[URIRef, Any]]:
        return {(p, o) for p, o in g.predicate_objects(s) if p in DESCRIPTIVE}

    changed = {s for s, p, _ in after if isinstance(s, URIRef) and p in DESCRIPTIVE}
    changed |= {s for s, p, _ in before if isinstance(s, URIRef) and p in DESCRIPTIVE}
    out: list[tuple[str, str]] = []
    for s in sorted(changed):
        if descriptive(before, s) == descriptive(after, s):
            continue
        if (s, RDF.type, None) not in after and (s, RDF.type, None) not in before:
            continue
        cites = [str(o) for o in after.objects(s, EVIDENCE) if isinstance(o, Literal)]
        if not cites:
            out.append((_local(s), "changed without a coa:evidence source"))
            continue
        term = schema.terms.get(s)
        problems = [_evidence_ok(c, term, docs, profiled, checked, train_ids, queries) for c in cites]
        if all(problems):
            out.append((_local(s), "; ".join(p for p in problems if p)))
    return out


def corpus(original_ontology: str, r2rml: str, docs: dict[str, str], questions: list[str], evidence: list[dict]) -> str:
    """Everything the agent may legitimately draw terms from."""
    parts = [original_ontology, r2rml, *docs.values(), *questions]
    parts += [str(e.get("text", "")) for e in evidence]
    return "\n".join(parts)


def evaluate_grounding(
    harness: Path,
    original_ontology: str,
    original_r2rml: str,
    candidate_ontology: str,
    added_literals: list[str],
    questions: list[str],
    train_ids: set[str],
) -> Grounding:
    """Run both checks on a candidate against the harness's record of what the agent saw."""
    docs = doc_texts(harness)
    evidence = read_evidence(harness)
    schema = read_schema(original_r2rml)
    cites = {str(o) for o in _evidence_literals(candidate_ontology)}
    text = [lit for lit in added_literals if lit not in cites]
    return Grounding(
        ungrounded=find_ungrounded(text, corpus(original_ontology, original_r2rml, docs, questions, evidence)),
        unsourced=find_unsourced(original_ontology, candidate_ontology, schema, docs, evidence, train_ids),
    )


def _evidence_literals(turtle: str) -> list[Literal]:
    g = Graph()
    g.parse(data=turtle, format="turtle")
    return [o for o in g.objects(None, EVIDENCE) if isinstance(o, Literal)]


def render_grounding(g: Grounding, limit: int = 20) -> list[str]:
    """Report lines for the agent (empty when clean)."""
    lines: list[str] = []
    if g.ungrounded:
        lines.append(
            f"UNGROUNDED TERMS ({len(g.ungrounded)}) — terms found nowhere in the schema, the data you profiled, "
            "the reference documents or the questions; they can only come from outside knowledge, which a company's "
            "own warehouse does not have. The candidate is rejected. Remove them:"
        )
        lines += [f"  - {term!r} in {lit!r}" for term, lit in g.ungrounded[:limit]]
    if g.unsourced:
        lines.append(
            f"UNSOURCED CHANGES ({len(g.unsourced)}) — every class or property whose description, labels or values "
            'you change needs coa:evidence "doc:<file>", "profile:<table>[.<column>]", "sql:<query id>" or '
            '"check:<question id>". '
            "The candidate is rejected:"
        )
        lines += [f"  - {subject}: {why}" for subject, why in g.unsourced[:limit]]
    return lines
