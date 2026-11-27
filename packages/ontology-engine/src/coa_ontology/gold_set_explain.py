# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""How the SQL that answered a gold-set question follows from the ontology.

For each question of a finished Validate via Gold Set job this reads the SQL the
checker generated and says, step by step, which ontology classes and properties
it uses and why: the words of the question that match their labels and synonyms,
the table and column each maps to in the R2RML, the join between two tables and
the relationship that declares it, what each code in a filter means according to
the property's description, and what the aggregation does.

Nothing here calls a model. Every statement is read from the ontology, the R2RML
or the parsed SQL, so the explanation shows what the ontology says, not what a
model thinks the SQL writer did. Where the question's words match nothing, the
step says so instead of inventing a reason.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from rdflib import OWL, RDF, RDFS, Graph, Namespace, URIRef
from rdflib.namespace import SKOS
from sqlglot import exp

_RR = Namespace("http://www.w3.org/ns/r2rml#")
_COA = Namespace("http://coa.amazon.com/vocab/coa#")
_DIALECTS = (None, "trino", "postgres")
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "by",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "in",
        "is",
        "it",
        "many",
        "much",
        "of",
        "on",
        "or",
        "the",
        "their",
        "there",
        "they",
        "this",
        "to",
        "was",
        "were",
        "what",
        "when",
        "which",
        "who",
        "with",
        "people",
        "person",
        "number",
    ]
)
_MAX_ITEMS = 12


@dataclass
class Term:
    """A class or property of the ontology, with the wording a question can match."""

    uri: str
    label: str = ""
    comment: str = ""
    synonyms: list[str] = field(default_factory=list)
    domain: str = ""
    range: str = ""
    object_property: bool = False


@dataclass
class Index:
    """The ontology and R2RML read into lookups."""

    terms: dict[str, Term] = field(default_factory=dict)
    # table -> (class uri, datasource id, key column)
    tables: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    # (table, column) -> property uri
    columns: dict[tuple[str, str], str] = field(default_factory=dict)
    # class uri -> table
    class_table: dict[str, str] = field(default_factory=dict)


def _bare(name: str) -> str:
    """``"public"."t"`` or ``"t"`` -> ``t``."""
    return name.replace('"', "").split(".")[-1].strip()


def _text(graph: Graph, subject: Any, predicate: Any) -> str:
    value = graph.value(subject, predicate)
    return str(value) if value is not None else ""


def build_index(ontology_turtle: str, r2rml_turtle: str) -> Index:
    """Read the ontology and its R2RML into lookups."""
    onto, mapping = Graph(), Graph()
    onto.parse(data=ontology_turtle, format="turtle")
    mapping.parse(data=r2rml_turtle, format="turtle")
    index = Index()
    for rdf_type, is_object in ((OWL.Class, False), (OWL.DatatypeProperty, False), (OWL.ObjectProperty, True)):
        for s in onto.subjects(RDF.type, rdf_type):
            if not isinstance(s, URIRef):
                continue
            domain, rng = onto.value(s, RDFS.domain), onto.value(s, RDFS.range)
            index.terms[str(s)] = Term(
                uri=str(s),
                label=_text(onto, s, RDFS.label),
                comment=_text(onto, s, RDFS.comment),
                synonyms=[str(o) for o in onto.objects(s, SKOS.altLabel)],
                domain=str(domain) if domain is not None else "",
                range=str(rng) if rng is not None else "",
                object_property=is_object,
            )
    for tmap in mapping.subjects(RDF.type, _RR.TriplesMap):
        table_node = mapping.value(tmap, _RR.logicalTable)
        name = _text(mapping, table_node, _RR.tableName) if table_node is not None else ""
        if not name:
            continue
        table = _bare(name)
        subject_map = mapping.value(tmap, _RR.subjectMap)
        cls = mapping.value(subject_map, _RR["class"]) if subject_map is not None else None
        template = _text(mapping, subject_map, _RR.template) if subject_map is not None else ""
        key = re.findall(r"\{\"?([^}\"]+)\"?\}", template)
        index.tables[table] = (
            str(cls) if cls is not None else "",
            _text(mapping, tmap, _COA.datasourceId),
            key[0] if key else "",
        )
        if cls is not None:
            index.class_table[str(cls)] = table
        for pom in mapping.objects(tmap, _RR.predicateObjectMap):
            predicate = mapping.value(pom, _RR.predicate)
            column = _text(mapping, mapping.value(pom, _RR.objectMap), _RR.column)
            if predicate is not None and column:
                index.columns[(table, _bare(column))] = str(predicate)
    return index


def _phrases(term: Term) -> list[str]:
    """The wordings of a term that can appear in a question: synonyms, then the label."""
    out = [p for p in [*term.synonyms, term.label] if p]
    return [p for p in dict.fromkeys(out) if len(p) > 2 and not re.fullmatch(r"[a-z_0-9]{1,8}", p)]


def _matched(question: str, term: Term) -> list[str]:
    """Wordings of the term the question uses: the phrase itself, or all its content words."""
    low = question.lower()
    words = set(re.findall(r"[a-z0-9]+", low))
    found = []
    for phrase in _phrases(term):
        p = phrase.lower()
        content = [w for w in re.findall(r"[a-z0-9]+", p) if w not in _STOP]
        if re.search(rf"(?<![a-z0-9]){re.escape(p)}(?![a-z0-9])", low) or (len(content) >= 2 and set(content) <= words):
            found.append(phrase)
    return found


def _shared_words(question: str, term: Term) -> list[str]:
    q = {w for w in re.findall(r"[a-z]{3,}", question.lower()) if w not in _STOP}
    t = set(re.findall(r"[a-z]{3,}", f"{term.label} {term.comment} {' '.join(term.synonyms)}".lower()))
    return sorted(q & t)[:6]


def _first_sentence(text: str, limit: int = 260) -> str:
    sentence = re.split(r"(?<=[.;])\s", text.strip(), maxsplit=1)[0]
    return sentence if len(sentence) <= limit else sentence[: limit - 1] + "…"


def _clauses(comment: str, literal: str, limit: int = 2) -> list[str]:
    """The parts of a description that state what a code means (``9 = yes``)."""
    pattern = re.compile(rf"(?<![\w.-]){re.escape(literal)}(?![\w-])")
    parts = re.split(r"[;]|(?<=[a-z)])\.\s", comment)
    return [p.strip(" .") for p in parts if pattern.search(p)][:limit]


@dataclass
class _Sql:
    tree: Any
    aliases: dict[str, str]
    tables: list[str]
    columns: list[tuple[str, str]]  # (table, column), in order of first use
    joins: list[tuple[tuple[str, str], tuple[str, str]]]
    filters: list[tuple[tuple[str, str], str, str]]  # ((table, column), operator, literal)
    aggregates: list[str]
    group_by: list[str]
    cases: list[str]
    casts: list[str]


def _parse(sql: str) -> Any:
    last: Exception | None = None
    for dialect in _DIALECTS:
        try:
            return sqlglot.parse_one(sql, read=dialect)
        except Exception as e:  # noqa: BLE001 — try the next dialect, then report the last error
            last = e
    raise ValueError(str(last))


def _resolve(col: exp.Column, aliases: dict[str, str], tables: list[str], index: Index) -> tuple[str, str]:
    name = col.name
    if col.table:
        return aliases.get(col.table, col.table), name
    owners = [t for t in tables if (t, name) in index.columns]
    return (owners[0] if owners else (tables[0] if len(tables) == 1 else "")), name


def analyze(sql: str, index: Index) -> _Sql:
    """The tables, columns, joins, conditions and aggregates of one SELECT."""
    tree = _parse(sql)
    aliases: dict[str, str] = {}
    tables: list[str] = []
    for t in tree.find_all(exp.Table):
        if t.name:
            tables.append(t.name)
            aliases[t.alias or t.name] = t.name
    tables = list(dict.fromkeys(tables))
    columns: list[tuple[str, str]] = []
    for c in tree.find_all(exp.Column):
        ref = _resolve(c, aliases, tables, index)
        if ref not in columns:
            columns.append(ref)
    joins: list[tuple[tuple[str, str], tuple[str, str]]] = []
    for j in tree.find_all(exp.Join):
        on = j.args.get("on")
        for eq in on.find_all(exp.EQ) if on is not None else []:
            left, right = eq.left, eq.right
            if isinstance(left, exp.Column) and isinstance(right, exp.Column):
                joins.append((_resolve(left, aliases, tables, index), _resolve(right, aliases, tables, index)))
    filters: list[tuple[tuple[str, str], str, str]] = []
    ops = {exp.EQ: "=", exp.NEQ: "<>", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<="}
    for node in tree.find_all(*ops):
        a, b = node.left, node.right
        a = a.this if isinstance(a, exp.Cast) else a
        if isinstance(a, exp.Column) and isinstance(b, exp.Literal):
            filters.append((_resolve(a, aliases, tables, index), ops[type(node)], b.name))
    for in_node in tree.find_all(exp.In):
        a = in_node.this.this if isinstance(in_node.this, exp.Cast) else in_node.this
        if isinstance(a, exp.Column):
            for lit in in_node.expressions:
                if isinstance(lit, exp.Literal):
                    filters.append((_resolve(a, aliases, tables, index), "=", lit.name))
    seen: set[tuple[Any, ...]] = set()
    unique = []
    for f in filters:
        if f not in seen:
            seen.add(f)
            unique.append(f)
    group = tree.args.get("group")
    return _Sql(
        tree=tree,
        aliases=aliases,
        tables=tables,
        columns=columns,
        joins=joins,
        filters=unique,
        aggregates=list(dict.fromkeys(a.sql() for a in tree.find_all(exp.AggFunc)))[:4],
        group_by=[g.sql() for g in group.expressions] if group is not None else [],
        cases=[c.sql() for c in tree.find_all(exp.Case)][:3],
        casts=list(dict.fromkeys(c.sql() for c in tree.find_all(exp.Cast)))[:4],
    )


def _item(text: str, detail: str = "") -> dict[str, str]:
    return {"text": text, "detail": detail} if detail else {"text": text}


def _name(index: Index, uri: str) -> str:
    term = index.terms.get(uri)
    return (term.label if term and term.label else uri.rsplit("#", 1)[-1]) or uri


def explain(question: dict[str, Any], index: Index, writer: dict[str, Any] | None = None) -> dict[str, Any]:
    """One question's step-by-step explanation (JSON-ready).

    ``writer`` is what the SQL writer retrieved and was given for this question (the
    worker's ``writer-context.json`` entry); without it the retrieval and prompt checks
    are left out.
    """
    text, sql = str(question.get("question") or ""), str(question.get("sql") or "").strip()
    out: dict[str, Any] = {"id": question.get("id"), "question": text, "sql": sql, "steps": []}
    steps: list[dict[str, Any]] = out["steps"]
    if not sql:
        reason = str(question.get("reason") or question.get("generated") or "no SQL was generated")
        out["steps"] = [{"title": "No SQL was generated", "items": [_item(reason)]}]
        return out
    try:
        q = analyze(sql, index)
    except ValueError as e:
        out["steps"] = [{"title": "The SQL could not be read", "items": [_item(str(e)[:300])]}]
        return out

    # 1. What the query does.
    what = []
    if q.aggregates:
        what.append(_item("Computes " + ", ".join(f"`{a}`" for a in q.aggregates)))
    if q.tables:
        what.append(_item("Reads " + ", ".join(f"`{t}`" for t in q.tables)))
    if q.group_by:
        what.append(_item("Groups by " + ", ".join(f"`{g}`" for g in q.group_by)))
    if q.filters:
        what.append(_item(f"Keeps rows by {len(q.filters)} condition(s), explained under Conditions, codes and casts"))
    steps.append({"title": "What the query computes", "items": what or [_item(sql[:200])]})
    writer = writer or {}
    prompt = str(writer.get("prompt") or "")
    if writer:
        steps.append(
            {"title": "Retrieval: what the SQL writer was offered", "items": _retrieval_items(q, writer, index)}
        )
        if prompt:
            out["promptContext"] = prompt

    # 2. Question wording -> ontology classes and properties.
    items: list[dict[str, str]] = []
    used_classes = [index.tables[t][0] for t in q.tables if t in index.tables and index.tables[t][0]]
    for cls_uri in used_classes:
        term = index.terms.get(cls_uri)
        if not term:
            continue
        hits = _matched(text, term)
        shared = _shared_words(text, term)
        why = (
            f"the question says {', '.join(repr(h) for h in hits)}"
            if hits
            else (f"the class description shares the words {', '.join(shared)}" if shared else "")
        )
        detail = _first_sentence(term.comment)
        if not why and term.comment:
            why = (
                "no label or synonym of the class appears in the question; "
                "it is used because the columns below belong to it"
            )
        items.append(
            _item(
                f"Class **{term.label or _name(index, cls_uri)}** ({q_table(index, cls_uri)})"
                + (f": {why}" if why else ""),
                detail,
            )
        )
    for table, column in q.columns[:40]:
        uri = index.columns.get((table, column))
        term = index.terms.get(uri or "")
        if not term:
            continue
        hits = _matched(text, term)
        if not hits and not any(f[0] == (table, column) for f in q.filters):
            continue
        why = (
            f"matches {', '.join(repr(h) for h in hits)} in the question"
            if hits
            else "named by the question's conditions"
        )
        items.append(
            _item(f"Property **{term.label or column}** (`{table}.{column}`): {why}", _first_sentence(term.comment))
        )
    steps.append(
        {
            "title": "Question wording → ontology",
            "items": items[:_MAX_ITEMS] or [_item("No class or property label matches the question's words.")],
        }
    )

    # 3. Ontology -> database (R2RML).
    items = []
    for t in q.tables:
        cls, source, key = index.tables.get(t, ("", "", ""))
        if cls:
            items.append(
                _item(
                    f"Class **{_name(index, cls)}** → table `{t}`" + (f" (one row per `{key}`)" if key else ""),
                    f"R2RML triples map for `{t}`" + (f", data source {source}" if source else ""),
                )
            )
        else:
            items.append(
                _item(f"Table `{t}` has no class in the R2RML", "the SQL reads a table the ontology does not map")
            )
    for table, column in q.columns[:40]:
        uri = index.columns.get((table, column))
        if uri:
            items.append(_item(f"Property **{_name(index, uri)}** → column `{table}.{column}`"))
    steps.append({"title": "Ontology → database schema (R2RML)", "items": items[: _MAX_ITEMS * 2]})

    # 4. Joins and keys.
    items = []
    for (t1, c1), (t2, c2) in q.joins:
        rel = _relationship(index, t1, c1, t2, c2)
        if rel:
            items.append(
                _item(
                    f"`{t1}.{c1}` = `{t2}.{c2}` follows the relationship **{rel.label}** "
                    f"({_name(index, rel.domain)} → {_name(index, rel.range)})",
                    _first_sentence(rel.comment),
                )
            )
        else:
            ids = [index.terms.get(index.columns.get(k, "")) for k in ((t1, c1), (t2, c2))]
            items.append(
                _item(
                    f"`{t1}.{c1}` = `{t2}.{c2}`: no relationship between these classes is declared",
                    " ".join(_first_sentence(i.comment) for i in ids if i and i.comment),
                )
            )
    if not q.joins:
        items.append(
            _item(
                "A single table is read, so no join is needed."
                if len(q.tables) <= 1
                else "Several tables are read but no join condition was found."
            )
        )
    steps.append({"title": "Joins and keys", "items": items})

    # 5. Conditions and what codes mean.
    items = []
    for (table, column), op, literal in q.filters:
        uri = index.columns.get((table, column))
        term = index.terms.get(uri or "")
        if not term:
            items.append(_item(f"`{table}.{column} {op} '{literal}'`", "the column has no description in the ontology"))
            continue
        clauses = _clauses(term.comment, literal)
        meaning = "; ".join(clauses) if clauses else _first_sentence(term.comment)
        if prompt and clauses:
            seen = any(c[:40] in prompt for c in clauses)
            meaning += " — this wording " + ("was" if seen else "was NOT found") + " in the prompt the writer received"
        items.append(_item(f"`{column} {op} '{literal}'` on **{term.label or column}**", meaning))
    for c in q.cases:
        items.append(
            _item(
                f"Translates codes with `{c[:160]}`",
                "the property description tells the SQL writer to output words, not codes",
            )
        )
    for c in q.casts:
        items.append(
            _item(
                f"Casts with `{c}`",
                "every column is declared text in the ontology, so numbers are cast before they are compared or summed",
            )
        )
    steps.append({"title": "Conditions, codes and casts", "items": items or [_item("The query has no conditions.")]})

    # 6. Result.
    expected = question.get("expectedAnswer")
    items = (
        [_item(f"The query returned **{question.get('generated')}**")]
        if question.get("generated") not in (None, "")
        else []
    )
    if expected not in (None, ""):
        items.append(
            _item(
                f"The gold set expects **{expected}**"
                + (f" (± {question['tolerance']})" if question.get("tolerance") else "")
            )
        )
    items.append(
        _item("It matches." if question.get("passedAfter") else "It does not match.", str(question.get("reason") or ""))
    )
    steps.append({"title": "Result", "items": items})
    for number, step in enumerate(steps, 1):
        step["title"] = f"{number}. {step['title']}"
    return out


def _retrieval_items(q: _Sql, writer: dict[str, Any], index: Index) -> list[dict[str, str]]:
    """What retrieval offered, in rank order, against the tables the SQL used."""
    retrieved = [str(t) for t in writer.get("retrieved") or []]
    expanded = [str(t) for t in writer.get("expanded") or []]
    added = [t for t in expanded if t not in retrieved]
    used = set(q.tables)
    items = []
    for rank, table in enumerate(retrieved[:_MAX_ITEMS], 1):
        cls = index.tables.get(table, ("",))[0]
        label = f" (class **{_name(index, cls)}**)" if cls else ""
        items.append(
            _item(f"#{rank} `{table}`{label}: " + ("used in the SQL" if table in used else "offered, not used"))
        )
    if len(retrieved) > _MAX_ITEMS:
        items.append(_item(f"…and {len(retrieved) - _MAX_ITEMS} more retrieved tables"))
    if added:
        items.append(
            _item(
                "Added by following foreign keys one step from the retrieved tables: "
                + ", ".join(f"`{t}`" + (" (used)" if t in used else "") for t in added)
            )
        )
    elif retrieved:
        items.append(_item("No further tables were added by foreign-key expansion."))
    missing = sorted(used - set(retrieved) - set(expanded))
    if missing:
        items.append(_item("The SQL reads " + ", ".join(f"`{t}`" for t in missing) + ", which retrieval did not offer"))
    if not retrieved:
        items.append(_item("Retrieval returned no tables for this question."))
    return items


def q_table(index: Index, cls_uri: str) -> str:
    """``table `t` `` for a class, or ``no table``."""
    table = index.class_table.get(cls_uri)
    return f"table `{table}`" if table else "no table"


def _relationship(index: Index, t1: str, c1: str, t2: str, c2: str) -> Term | None:
    classes = {index.tables.get(t, ("",))[0] for t in (t1, t2)}
    best: Term | None = None
    for term in index.terms.values():
        if not term.object_property or {term.domain, term.range} != classes:
            continue
        if (
            f"{t1}.{c1}" in term.comment
            and f"{t2}.{c2}" in term.comment
            or f"{t2}.{c2}" in term.comment
            and f"{t1}.{c1}" in term.comment
        ):
            return term
        best = best or term
    return best


def explain_job(
    questions: list[dict[str, Any]],
    ontology_turtle: str,
    r2rml_turtle: str,
    writer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``{question id: explanation}`` for every question of a finished job.

    ``writer`` maps a question id to what the SQL writer retrieved and was given.
    """
    index = build_index(ontology_turtle, r2rml_turtle)
    result = {}
    for q in questions:
        try:
            result[str(q.get("id"))] = explain(q, index, (writer or {}).get(str(q.get("id"))))
        except Exception as e:  # noqa: BLE001 — one unreadable question must not hide the others
            result[str(q.get("id"))] = {
                "id": q.get("id"),
                "question": q.get("question"),
                "sql": q.get("sql"),
                "steps": [
                    {"title": "The explanation could not be built", "items": [_item(f"{type(e).__name__}: {e}"[:300])]}
                ],
            }
    return result
