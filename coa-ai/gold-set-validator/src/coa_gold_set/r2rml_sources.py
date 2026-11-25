# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The data source ids an R2RML mapping names (``coa:datasourceId``).

COA's induction binds the COA vocabulary to the ``scl:`` prefix, and other
writers use ``coa:`` or the full IRI, so the predicate is matched under any
prefix. A regex rather than a Turtle parse, so fragments without prefix
declarations still match.
"""

from __future__ import annotations

import re

DATASOURCE_RE = re.compile(r'(?:\b[A-Za-z][\w-]*:datasourceId|<[^>]*#datasourceId>)\s+"([^"]+)"')


def datasource_ids(r2rml: str) -> set[str]:
    """Every distinct data source id the mapping names."""
    return set(DATASOURCE_RE.findall(r2rml))
