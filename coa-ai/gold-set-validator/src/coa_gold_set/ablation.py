# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ontology-level ablation: how much of the score is the ontology's own knowledge?

A gold-set score on a well-known public dataset mixes two things: what the
ontology tells the SQL writer, and what the model already knows from training.
Re-answering the same questions with progressively degraded copies of one
ontology separates them. The gap between ``bare`` and ``full`` is the lift the
ontology adds; a high ``bare`` score means the model needed no help.

Levels, each derived from the ontology under test and its R2RML:

``bare``    Labels are the physical table and column names. No comments, alternative
            labels or value lists. What induction yields before any AI enrichment;
            the null baseline.
``labels``  Keeps the labels and alternative labels, drops every description and
            value list. Names help; nothing explains them.
``full``    The ontology unchanged.

Only annotation triples are removed. Classes, properties, domains, ranges and the
R2RML are untouched, so every level queries the same tables and columns.
"""

from __future__ import annotations

from enum import StrEnum

from rdflib import OWL, RDF, RDFS, Graph, Literal, URIRef
from rdflib.namespace import SKOS

R2RML = "http://www.w3.org/ns/r2rml#"
_RR_LOGICAL_TABLE = URIRef(R2RML + "logicalTable")
_RR_TABLE_NAME = URIRef(R2RML + "tableName")
_RR_SUBJECT_MAP = URIRef(R2RML + "subjectMap")
_RR_CLASS = URIRef(R2RML + "class")
_RR_POM = URIRef(R2RML + "predicateObjectMap")
_RR_PREDICATE = URIRef(R2RML + "predicate")
_RR_OBJECT_MAP = URIRef(R2RML + "objectMap")
_RR_COLUMN = URIRef(R2RML + "column")

# Predicates that stay on a class or property at every level.
_STRUCTURAL = {RDF.type, RDFS.domain, RDFS.range, RDFS.subClassOf, RDFS.subPropertyOf, OWL.inverseOf}
_LABELS = {RDFS.label, SKOS.altLabel}
_TERMS = {OWL.Class, OWL.DatatypeProperty, OWL.ObjectProperty, OWL.AnnotationProperty, RDFS.Class, RDF.Property}


class Level(StrEnum):
    """How much of the ontology's own knowledge the SQL writer gets."""

    bare = "bare"
    labels = "labels"
    full = "full"


ALL_LEVELS = [Level.bare, Level.labels, Level.full]


def parse_levels(text: str) -> list[Level]:
    """``"bare,full"`` to levels, in the order given, no repeats."""
    out: list[Level] = []
    for part in (p.strip() for p in text.split(",") if p.strip()):
        try:
            level = Level(part)
        except ValueError:
            raise ValueError(f"unknown level {part!r}; choose from {', '.join(lv.value for lv in Level)}") from None
        if level not in out:
            out.append(level)
    if not out:
        raise ValueError("no levels given")
    return out


def _unquote(name: str) -> str:
    """``"public"."t01"`` to ``t01``; ``t01`` to ``t01``."""
    return name.rsplit(".", 1)[-1].strip().strip('"')


def physical_names(r2rml_turtle: str) -> dict[URIRef, str]:
    """Class IRI to table name and property IRI to column name, read from the R2RML."""
    g = Graph()
    g.parse(data=r2rml_turtle, format="turtle")
    names: dict[URIRef, str] = {}
    for tmap in set(g.subjects(_RR_LOGICAL_TABLE, None)):
        table = next((str(t) for lt in g.objects(tmap, _RR_LOGICAL_TABLE) for t in g.objects(lt, _RR_TABLE_NAME)), None)
        if table:
            for sm in g.objects(tmap, _RR_SUBJECT_MAP):
                for cls in g.objects(sm, _RR_CLASS):
                    if isinstance(cls, URIRef):
                        names[cls] = _unquote(table)
        for pom in g.objects(tmap, _RR_POM):
            columns = [str(c) for om in g.objects(pom, _RR_OBJECT_MAP) for c in g.objects(om, _RR_COLUMN)]
            for pred in g.objects(pom, _RR_PREDICATE):
                if columns and isinstance(pred, URIRef):
                    names[pred] = columns[0]
    return names


def _local_name(iri: URIRef) -> str:
    return str(iri).rsplit("#", 1)[-1].rsplit("/", 1)[-1]


def degrade(ontology_turtle: str, r2rml_turtle: str, level: Level | str) -> str:
    """The ontology at ``level``, as Turtle. ``full`` returns the input unchanged."""
    level = Level(level)
    if level is Level.full:
        return ontology_turtle
    g = Graph()
    g.parse(data=ontology_turtle, format="turtle")
    terms = {s for t in _TERMS for s in g.subjects(RDF.type, t) if isinstance(s, URIRef)}
    keep = _STRUCTURAL | (_LABELS if level is Level.labels else set())
    for s, p, o in list(g):
        if s in terms and p not in keep and p != RDFS.label:
            g.remove((s, p, o))
    if level is Level.bare:
        names = physical_names(r2rml_turtle)
        for s in terms:
            g.remove((s, RDFS.label, None))
            g.add((s, RDFS.label, Literal(names.get(s) or _local_name(s))))
    return g.serialize(format="turtle")
