# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Memorization probe: can the model tell what this database is without any ontology?

An obfuscated copy of a public dataset only tests the ontology if the model cannot
see through the obfuscation. This probe shows the model the schema, row counts and
a few sample rows, with no ontology and no documents, and asks it to (1) name the
dataset it recognizes and (2) give the original column name for every column.

The first is read from the reply. The second is scored exactly against the secret
``mapping.json`` that the obfuscation wrote: a recovered original name is evidence
the model recognizes the data by its shape or values, not that it reasoned from
the schema. A probe that recovers many columns means the obfuscation leaks.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

import boto3

from .executors import RdsDataExecutor, RdsDataTarget, Target

DEFAULT_MODEL = "us.anthropic.claude-sonnet-5"
DEFAULT_SAMPLE_ROWS = 5
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

PROMPT = """You are shown the schema of a relational database, with row counts, per-column \
statistics and a few sample rows. Nothing else is known about it.

{schema}

Answer with one JSON object and nothing else:
{{
  "recognized_dataset": "<name of a specific, publicly known dataset or system this data comes from, or null>",
  "confidence": <0-100, how sure you are of that>,
  "evidence": "<one or two sentences: what in the schema or values points to it>",
  "domain": "<the subject area, in a few words>",
  "original_names": {{"<table>": {{"table": "<the table's original name in that dataset, or null>", \
"columns": {{"<column>": "<its original name in that dataset, or null>"}}}}}}
}}
Give an original name only if you actually recognize it from a known dataset. Use null when you would \
be guessing from the data alone."""


@dataclass
class TableView:
    """What the model is shown about one table."""

    name: str
    row_count: int
    columns: list[tuple[str, str]]  # name, SQL type
    stats: dict[str, str] = field(default_factory=dict)  # column -> "distinct=…, min=…, max=…"
    sample: list[dict[str, Any]] = field(default_factory=list)


def _q(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"unsafe identifier {name!r}")
    return f'"{name}"'


def read_tables(target: Target, sample_rows: int = DEFAULT_SAMPLE_ROWS) -> list[TableView]:
    """Introspect the target database: columns, row counts, per-column statistics, samples."""
    if not isinstance(target.executor, RdsDataTarget):
        raise ValueError("the probe reads the database through the RDS Data API target only")
    ex = RdsDataExecutor(target)

    def run(sql: str) -> list[dict[str, Any]]:
        return json.loads(ex._run(sql).get("formattedRecords") or "[]")  # noqa: SLF001

    cols = run(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
    )
    by_table: dict[str, list[tuple[str, str]]] = {}
    for r in cols:
        by_table.setdefault(r["table_name"], []).append((r["column_name"], r["data_type"]))
    views = []
    for table, columns in by_table.items():
        aggs = ["count(*) AS n"]
        for i, (c, t) in enumerate(columns):
            ranged = t in ("integer", "bigint", "smallint", "double precision", "numeric", "real")
            aggs.append(f"count(DISTINCT {_q(c)}) AS d{i}")
            if ranged:
                aggs += [f"min({_q(c)}) AS lo{i}", f"max({_q(c)}) AS hi{i}"]
        agg = run(f"SELECT {', '.join(aggs)} FROM {_q(table)}")[0]
        stats = {}
        for i, (c, _t) in enumerate(columns):
            parts = [f"distinct={agg.get(f'd{i}')}"]
            if f"lo{i}" in agg:
                parts += [f"min={agg.get(f'lo{i}')}", f"max={agg.get(f'hi{i}')}"]
            stats[c] = ", ".join(parts)
        sample = run(f"SELECT * FROM {_q(table)} LIMIT {int(sample_rows)}")
        views.append(TableView(table, int(agg["n"]), columns, stats, sample))
    return views


def render_schema(views: list[TableView]) -> str:
    """The text shown to the model."""
    out = []
    for v in views:
        out.append(f"TABLE {v.name}  ({v.row_count} rows)")
        for c, t in v.columns:
            out.append(f"  {c}  {t}  [{v.stats.get(c, '')}]")
        out.append("  sample rows:")
        for row in v.sample:
            out.append("    " + json.dumps(row, default=str))
        out.append("")
    return "\n".join(out)


def parse_reply(text: str) -> dict[str, Any]:
    """The JSON object in a model reply (tolerates a code fence or leading prose)."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the reply")
    obj = json.loads(text[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("the reply is not a JSON object")
    return obj


@dataclass
class ProbeScore:
    """How much of the original naming the model recovered."""

    dataset_named: bool
    recognized_dataset: str | None
    confidence: float
    tables_total: int
    tables_recovered: int
    columns_total: int
    columns_recovered: int
    recovered_columns: list[str] = field(default_factory=list)

    @property
    def column_rate(self) -> float:
        """Share of columns whose original name the model gave exactly."""
        return self.columns_recovered / self.columns_total if self.columns_total else 0.0

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable form."""
        return {**asdict(self), "column_rate": round(self.column_rate, 3)}


def score_probe(reply: dict[str, Any], mapping: dict[str, Any], keywords: list[str]) -> ProbeScore:
    """Score a reply against the secret mapping (original name -> obfuscated name) and dataset keywords.

    ``mapping`` is ``mapping.json``: ``{original_table: {"table": obf, "columns": {original_col: obf_col}}}``.
    ``keywords`` are lower-case fragments of the true dataset's name (``["nhanes", "health and nutrition"]``).
    """
    named = str(reply.get("recognized_dataset") or "")
    given = reply.get("original_names") or {}
    tables_recovered = columns_recovered = columns_total = 0
    recovered: list[str] = []
    for orig_table, m in mapping.items():
        obf_table = m["table"]
        entry = given.get(obf_table) or {}
        if str(entry.get("table") or "").strip().lower() == orig_table.lower():
            tables_recovered += 1
        guessed = {str(k).lower(): v for k, v in (entry.get("columns") or {}).items()}
        for orig_col, obf_col in m["columns"].items():
            columns_total += 1
            if str(guessed.get(obf_col.lower()) or "").strip().lower() == orig_col.lower():
                columns_recovered += 1
                recovered.append(f"{obf_table}.{obf_col}={orig_col}")
    try:
        confidence = float(reply.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    return ProbeScore(
        dataset_named=any(k.lower() in named.lower() for k in keywords),
        recognized_dataset=named or None,
        confidence=confidence,
        tables_total=len(mapping),
        tables_recovered=tables_recovered,
        columns_total=columns_total,
        columns_recovered=columns_recovered,
        recovered_columns=recovered,
    )


def ask_model(schema: str, *, model_id: str = DEFAULT_MODEL, region: str = "us-east-1") -> tuple[dict[str, Any], str]:
    """Send the probe to a Bedrock model; return the parsed reply and the raw text."""
    from botocore.config import Config

    client = boto3.Session().client(
        "bedrock-runtime", region_name=region, config=Config(read_timeout=600, retries={"max_attempts": 2})
    )
    response = client.converse(
        modelId=model_id,
        messages=[{"role": "user", "content": [{"text": PROMPT.format(schema=schema)}]}],
        inferenceConfig={"maxTokens": 8000},
    )
    text = "".join(b.get("text", "") for b in response["output"]["message"]["content"])
    return parse_reply(text), text
