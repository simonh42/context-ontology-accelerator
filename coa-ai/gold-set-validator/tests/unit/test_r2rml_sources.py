# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from coa_gold_set import confirm as cf
from coa_gold_set.r2rml_sources import datasource_ids

# COA's induction writes the COA vocabulary under the scl: prefix.
INDUCED = """@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix scl: <http://coa.amazon.com/vocab/coa#> .
<urn:map:a> a rr:TriplesMap ; scl:datasourceId "ds-1" ; scl:sourceSchema "public" .
<urn:map:b> a rr:TriplesMap ; scl:datasourceId "ds-1" .
"""


def test_reads_the_source_under_any_prefix_or_the_full_iri() -> None:
    assert datasource_ids(INDUCED) == {"ds-1"}
    assert datasource_ids('<urn:m> coa:datasourceId "ds-2" .') == {"ds-2"}
    assert datasource_ids('<urn:m> <http://coa.amazon.com/vocab/coa#datasourceId> "ds-3" .') == {"ds-3"}


def test_counts_distinct_sources() -> None:
    assert datasource_ids(INDUCED + '<urn:map:c> scl:datasourceId "ds-9" .') == {"ds-1", "ds-9"}
    assert datasource_ids('<urn:m> scl:sourceSchema "public" .') == set()


def test_confirmation_retargets_an_induced_mapping() -> None:
    _, r2rml = cf.rewrite_for_namespace("", INDUCED, "00000000-0000-0000-0000-000000000000", "new-src")
    assert datasource_ids(r2rml) == {"new-src"}
