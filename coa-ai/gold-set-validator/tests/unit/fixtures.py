# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A two-table proposal (person + reading) in the shape the inducer emits."""

from coa_common.constants import VOCAB_URI

ONT = "http://example.org/ns/test/ontology/induced#"

ONTOLOGY_TTL = f"""
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd:  <http://www.w3.org/2001/XMLSchema#> .
@prefix ex:   <{ONT}> .
<{ONT}> a owl:Ontology .
ex:Demo a owl:Class ; rdfs:label "demo" .
ex:demo_seqn a owl:DatatypeProperty ; rdfs:domain ex:Demo ; rdfs:range xsd:integer ; rdfs:label "seqn" .
ex:demo_riagendr a owl:DatatypeProperty ; rdfs:domain ex:Demo ; rdfs:range xsd:integer ; rdfs:label "riagendr" .
ex:Bpx a owl:Class ; rdfs:label "bpx" .
ex:bpx_seqn a owl:DatatypeProperty ; rdfs:domain ex:Bpx ; rdfs:range xsd:integer ; rdfs:label "seqn" .
ex:bpx_bpxsy1 a owl:DatatypeProperty ; rdfs:domain ex:Bpx ; rdfs:range xsd:double ; rdfs:label "bpxsy1" .
ex:bpx_demo a owl:ObjectProperty ; rdfs:domain ex:Bpx ; rdfs:range ex:Demo ; rdfs:label "bpx_demo" .
"""

R2RML_TTL = f"""
@prefix rr:  <http://www.w3.org/ns/r2rml#> .
@prefix coa: <{VOCAB_URI}> .
@prefix ex:  <{ONT}> .
<urn:map:demo> a rr:TriplesMap ;
    coa:datasourceId "ds-1" ;
    rr:logicalTable [ rr:tableName "\\"public\\".\\"demo\\"" ] ;
    rr:subjectMap [ rr:class ex:Demo ; rr:template "http://example.org/demo/{{seqn}}" ] ;
    rr:predicateObjectMap [ rr:predicate ex:demo_riagendr ; rr:objectMap [ rr:column "riagendr" ] ] .
<urn:map:bpx> a rr:TriplesMap ;
    coa:datasourceId "ds-1" ;
    rr:logicalTable [ rr:tableName "\\"public\\".\\"bpx\\"" ] ;
    rr:subjectMap [ rr:class ex:Bpx ; rr:template "http://example.org/bpx/{{seqn}}" ] ;
    rr:predicateObjectMap [ rr:predicate ex:bpx_bpxsy1 ; rr:objectMap [ rr:column "bpxsy1" ] ] .
"""
