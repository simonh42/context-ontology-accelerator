# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SQL first: let the agent find an answer's conditions and joins, then explain them.

``find`` locates a number when one column, one pair of codes or one threshold
explains it. Many answers need more: a join between tables, several conditions,
a weighted sum, a sentinel value excluded. The agent writes a candidate SELECT in
``query.sql`` and runs it; the result is compared with every train answer. When
a query reproduces an answer, the agent knows which tables, columns, codes and
joins the question depends on, and writes down what they mean in the ontology
(citing the query), so the chatbot's own SQL writer can find them.

The query runs read-only, with the same safety gate as the chatbot's SQL (only
SELECT, no dangerous functions, Cedar), and may read only the tables the original
R2RML maps.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import sqlglot

from .executors import Target, build_executor
from .gold_set import GoldQuestion, Match
from .grounding import Schema
from .scoring import Answer, score

QUERY_FILE = "query.sql"
MAX_SQL_CHARS = 8000
MAX_ROWS_SHOWN = 20
MAX_ROWS = 200
TIMEOUT_SECONDS = 30

# COA dialect names to sqlglot's.
_SQLGLOT = {
    "postgresql": "postgres",
    "postgres": "postgres",
    "redshift": "redshift",
    "mysql": "mysql",
    "mariadb": "mysql",
    "athena": "trino",
    "trino": "trino",
    "presto": "trino",
    "databricks": "databricks",
    "spark": "spark",
    "snowflake": "snowflake",
}


class QueryRefused(ValueError):
    """The query is not a safe read of the mapped tables."""


def sqlglot_dialect(dialect: str) -> str:
    """The sqlglot dialect for a COA target dialect."""
    return _SQLGLOT.get(dialect.lower(), "postgres")


def check_query(sql: str, schema: Schema, dialect: str, namespace: str = "") -> tuple[list[str], list[str]]:
    """Refuse anything but a safe SELECT of mapped tables; return the tables and columns it reads."""
    if not sql.strip():
        raise QueryRefused(f"{QUERY_FILE} is empty: write one SELECT statement in it")
    if len(sql) > MAX_SQL_CHARS:
        raise QueryRefused(f"the query is longer than {MAX_SQL_CHARS} characters")
    from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
    from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError

    read = sqlglot_dialect(dialect)
    firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(allow_without_roles=True))
    mapped = sorted(schema.tables)
    try:
        result = firewall.evaluate(
            sql,
            {"userId": "gold-set-checker", "globalRoles": ["platform-admin"], "tableAllowlist": mapped},
            namespace=namespace,
            dialect=read,
        )
    except UnsafeSQLError as e:
        raise QueryRefused(f"not a safe read-only SELECT: {e}") from None
    if result.denied:
        raise QueryRefused(f"{result.reason or 'refused by the SQL firewall'} (mapped tables: {', '.join(mapped)})")
    by_lower = {name.lower(): name for name in schema.tables}
    read_tables = [t for t in SQLFirewall.referenced_tables(sql, dialect=read) if t]
    unknown = [t for t in read_tables if t.lower() not in by_lower]
    tables = [by_lower[t.lower()] for t in read_tables if t.lower() in by_lower]
    if unknown or not tables:
        raise QueryRefused(
            f"the query must read only mapped tables ({', '.join(mapped)}); it reads {read_tables or 'none'}"
        )
    parsed = sqlglot.parse_one(sql, read=read)
    known_columns = {c for t in tables for c in schema.tables[t].columns}
    columns = sorted({c.name for c in parsed.find_all(sqlglot.exp.Column) if c.name in known_columns})
    return tables, columns


def run_query(target: Target, schema: Schema, sql: str, tables: list[str]) -> tuple[list[str], list[list[Any]], bool]:
    """Run the checked query; returns columns, rows (at most MAX_ROWS) and whether it was cut."""
    executor = build_executor(target)
    result = asyncio.run(
        executor.execute(
            sql,
            namespace=target.namespace or "",
            data_source_id=schema.tables[tables[0]].datasource,
            max_rows=MAX_ROWS,
            timeout_seconds=TIMEOUT_SECONDS,
        )
    )
    columns = list(result.columns)
    rows = [[r.get(c) for c in columns] if isinstance(r, dict) else list(r) for r in result.rows]
    return columns, rows, bool(getattr(result, "truncated", False))


def matching_answers(columns: list[str], rows: list[list[Any]], questions: list[GoldQuestion]) -> list[str]:
    """Train questions whose expected answer this result reproduces (refusal questions never match)."""
    answer = Answer(rows=rows, columns=columns)
    return [q.id for q in questions if q.match is not Match.refusal and rows and score(q, answer).passed]


def next_query_id(log: list[dict[str, Any]]) -> str:
    """S1, S2, … in the order run."""
    return f"S{sum(1 for e in log if e.get('kind') == 'sql') + 1}"


def render(qid: str, sql: str, columns: list[str], rows: list[list[Any]], cut: bool, matches: list[str]) -> str:
    """The report the agent reads."""
    lines = [f'QUERY {qid} ({len(rows)} row(s){", cut" if cut else ""}). Cite it as "sql:{qid}".']
    if matches:
        lines.append(
            f"MATCHES the expected answer of: {', '.join(matches)}. Now explain in the ontology what the "
            "tables, columns, codes, filters and joins it uses MEAN, so the chatbot's SQL writer can find them."
        )
    else:
        lines.append("Matches no expected answer.")
    lines.append("sql: " + " ".join(sql.split())[:1500])
    lines.append(f"columns: {columns}")
    for row in rows[:MAX_ROWS_SHOWN]:
        lines.append(f"row: {json.dumps(row, default=str)}")
    if len(rows) > MAX_ROWS_SHOWN:
        lines.append(f"… {len(rows) - MAX_ROWS_SHOWN} more row(s)")
    return "\n".join(lines) + "\n"


def read_query(workspace: Path) -> str:
    """The agent's query, without a trailing semicolon."""
    path = workspace / QUERY_FILE
    if not path.exists():
        raise QueryRefused(f"write one SELECT statement in {QUERY_FILE} first")
    return re.sub(r";\s*$", "", path.read_text(encoding="utf-8", errors="replace").strip())
