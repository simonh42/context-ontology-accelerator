# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from coa_ontology import gold_set_explain as ex

NS = "http://coa.amazon.com/namespace/n/ontology/induced#"
ONTOLOGY = f"""@prefix ind: <{NS}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
@prefix scl: <http://coa.amazon.com/vocab/coa#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

ind:DwPwxng8 a owl:Class ; rdfs:label "dw_pwxng8" ;
  rdfs:comment "Health questionnaire answers (high blood pressure), one row per person, pooled 2017-March 2020." .
ind:FctLnzo5 a owl:Class ; rdfs:label "fct_lnzo5" ;
  rdfs:comment "Person demographics, pooled 2017-March 2020." .
ind:dwPwxng8_f2850 a owl:DatatypeProperty ; rdfs:label "hypertension diagnosis" ;
  skos:altLabel "told high blood pressure" ;
  rdfs:comment "Whether a doctor ever gave a diagnosis. 9 = yes; 7 = no; 1 = refused or don't know (a non-answer)." ;
  rdfs:domain ind:DwPwxng8 ; rdfs:range xsd:string .
ind:dwPwxng8_entityId a owl:DatatypeProperty ; rdfs:label "person id" ;
  rdfs:comment "Equals subj_no of fct_lnzo5." ; rdfs:domain ind:DwPwxng8 ; rdfs:range xsd:string .
ind:fctLnzo5_subjNo a owl:DatatypeProperty ; rdfs:label "person id" ;
  rdfs:comment "Equals entity_id of dw_pwxng8." ; rdfs:domain ind:FctLnzo5 ; rdfs:range xsd:string .
ind:fctLnzo5_cpv a owl:DatatypeProperty ; rdfs:label "age in years" ; skos:altLabel "age" ;
  rdfs:comment "Age in whole years. Adults are aged 18 and over." ; rdfs:domain ind:FctLnzo5 ; rdfs:range xsd:string .
ind:fctLnzo5_kwbtl a owl:DatatypeProperty ; rdfs:label "sex" ;
  rdfs:comment "W4 = female, F7 = male. Output the words, not the codes." ;
  rdfs:domain ind:FctLnzo5 ; rdfs:range xsd:string .
ind:dwPwxng8_person a owl:ObjectProperty ; rdfs:label "questionnaire of person" ;
  rdfs:comment "dw_pwxng8.entity_id = fct_lnzo5.subj_no" ; rdfs:domain ind:DwPwxng8 ; rdfs:range ind:FctLnzo5 .
"""


def _tmap(table: str, cls: str, key: str, columns: dict[str, str]) -> str:
    poms = " ".join(
        f'[ rr:predicate ind:{pred} ; rr:objectMap [ rr:column "\\"{col}\\"" ] ] ,' for col, pred in columns.items()
    ).rstrip(",")
    return f"""ind:TriplesMap_{cls} a rr:TriplesMap ;
  scl:datasourceId "ds-1" ;
  rr:logicalTable [ rr:tableName "\\"{table}\\"" ] ;
  rr:subjectMap [ rr:class ind:{cls} ;
     rr:template "{NS}{table}/{{\\"{key}\\"}}" ] ;
  rr:predicateObjectMap {poms} .
"""


R2RML = (
    f"@prefix ind: <{NS}> .\n"
    "@prefix rr: <http://www.w3.org/ns/r2rml#> .\n"
    "@prefix scl: <http://coa.amazon.com/vocab/coa#> .\n"
    + _tmap("dw_pwxng8", "DwPwxng8", "entity_id", {"f2850": "dwPwxng8_f2850", "entity_id": "dwPwxng8_entityId"})
    + _tmap(
        "fct_lnzo5",
        "FctLnzo5",
        "subj_no",
        {"subj_no": "fctLnzo5_subjNo", "cpv": "fctLnzo5_cpv", "kwbtl": "fctLnzo5_kwbtl"},
    )
)


def _steps(question: str, sql: str, **extra) -> dict:
    index = ex.build_index(ONTOLOGY, R2RML)
    return ex.explain({"id": "q", "question": question, "sql": sql, **extra}, index)


def _text(explanation: dict) -> str:
    return "\n".join(i["text"] + " " + i.get("detail", "") for s in explanation["steps"] for i in s["items"])


def test_index_maps_tables_to_classes_and_columns_to_properties() -> None:
    index = ex.build_index(ONTOLOGY, R2RML)
    assert index.tables["dw_pwxng8"] == (NS + "DwPwxng8", "ds-1", "entity_id")
    assert index.columns[("fct_lnzo5", "cpv")] == NS + "fctLnzo5_cpv"
    assert index.class_table[NS + "FctLnzo5"] == "fct_lnzo5"


def test_a_filter_code_is_explained_from_the_property_description() -> None:
    e = _steps(
        "How many people refused or did not know whether they had been told they have high blood pressure?",
        "SELECT COUNT(*) AS count_all FROM dw_pwxng8 WHERE f2850 = '1'",
        generated="12",
        expectedAnswer="12",
        passedAfter=True,
    )
    assert [s["title"][:2] for s in e["steps"]] == ["1.", "2.", "3.", "4.", "5.", "6."]
    text = _text(e)
    assert "'told high blood pressure'" in text  # the synonym found in the question
    assert "1 = refused or don't know" in text  # what code 1 means
    assert "no join is needed" in text
    assert "table `dw_pwxng8`" in text and "column `dw_pwxng8.f2850`" in text
    assert "The query returned **12**" in text and "It matches." in text


def test_a_join_is_explained_by_the_declared_relationship() -> None:
    e = _steps(
        "How many men aged 60 or over were told they have high blood pressure?",
        "SELECT COUNT(*) FROM dw_pwxng8 q JOIN fct_lnzo5 p ON q.entity_id = p.subj_no "
        "WHERE q.f2850 = '9' AND CAST(p.cpv AS INTEGER) >= 60 AND p.kwbtl = 'F7'",
    )
    text = _text(e)
    assert "relationship **questionnaire of person**" in text
    assert "dw_pwxng8.entity_id = fct_lnzo5.subj_no" in text
    assert "9 = yes" in text and "F7 = male" in text
    assert "Casts with" in text and "age" in text


def test_a_question_that_matches_nothing_says_so() -> None:
    e = _steps("What colour is the sky?", "SELECT COUNT(*) FROM fct_lnzo5")
    assert "no label or synonym of the class appears in the question" in _text(e)


def test_unmapped_table_and_unreadable_sql_are_reported() -> None:
    assert "no class in the R2RML" in _text(_steps("q", "SELECT COUNT(*) FROM mystery"))
    assert _steps("q", "SELEC FROM WHERE (")["steps"][0]["title"] == "The SQL could not be read"


def test_a_question_without_sql_explains_why() -> None:
    e = _steps("q", "", reason="declined: NOT_ANSWERABLE_FIELD: no field")
    assert e["steps"][0]["title"] == "No SQL was generated"
    assert "NOT_ANSWERABLE_FIELD" in _text(e)


def test_explain_job_keeps_going_when_one_question_fails() -> None:
    out = ex.explain_job(
        [{"id": "a", "question": "q", "sql": "SELECT 1 FROM fct_lnzo5"}, {"id": "b", "sql": ""}], ONTOLOGY, R2RML
    )
    assert set(out) == {"a", "b"}
