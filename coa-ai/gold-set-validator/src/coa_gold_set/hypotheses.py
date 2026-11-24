# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hypothesize and test: how the agent grounds a question's concepts in an unknown schema.

On a warehouse whose names say nothing, the agent cannot know which table holds
"participants" or which code means "told they have high blood pressure". It
proposes a grounding (a description, code meanings, a join), and the harness
tests it by answering the questions it should affect against that ontology. A
hypothesis that answers more questions correctly is kept; one that does not is
rolled back, and the agent tries something else.

``find <number>``  Answer-guided search. Where does a train answer occur in the
                   data: a table's row count, a column's non-null count or number
                   of distinct values, the count of one value, a value's share of a
                   column (percent), or a column's mean. A match is a candidate
                   grounding, never a proof: a count can match by coincidence.
``try [ids]``      Score the workspace ontology against the last accepted one on the
                   named train questions, plus the passing questions its change could
                   break (those whose SQL reads a table the change touches). Kept when
                   more questions pass than fail; otherwise the workspace is rolled
                   back. Every try is logged; only kept hypotheses reach the harness.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rdflib import Graph, URIRef
from rdflib.compare import graph_diff, to_isomorphic

from .executors import Target, build_executor
from .grounding import Schema, _quote

ACCEPTED_DIR = "accepted"
RESULTS_FILE = "results.json"
LOG_FILE = "hypotheses.jsonl"
INDEX_FILE = "value_index.json"
HYPOTHESIS_NOTE = "hypothesis.md"
MAX_LISTED_VALUES = 60
MAX_FIND_MATCHES = 40


# ── Value index (for find) ──────────────────────────────────────────────


def build_value_index(target: Target, schema: Schema) -> dict[str, Any]:
    """Row counts, and per column: non-null count, distinct count, mean, and value counts when few."""
    executor = build_executor(target)
    dialect = target.dialect

    def run(sql: str, datasource: str) -> list[dict[str, Any]]:
        result = asyncio.run(
            executor.execute(
                sql, namespace=target.namespace or "", data_source_id=datasource, max_rows=1000, timeout_seconds=60
            )
        )
        return [dict(r) for r in result.rows]

    tables: dict[str, Any] = {}
    for name, t in sorted(schema.tables.items()):
        src = _quote(name, dialect)
        rows = int(run(f"SELECT count(*) AS n FROM {src}", t.datasource)[0]["n"])
        cols: dict[str, Any] = {}
        for col in t.columns:
            q = _quote(col, dialect)
            agg = run(f"SELECT count({q}) AS present, count(DISTINCT {q}) AS d FROM {src}", t.datasource)[0]
            entry: dict[str, Any] = {"present": int(agg["present"] or 0), "distinct": int(agg["d"] or 0)}
            try:
                mean = run(f"SELECT avg({q}) AS m FROM {src}", t.datasource)[0]["m"]
                entry["mean"] = float(mean) if mean is not None else None
            except Exception:  # noqa: BLE001 — a text column has no mean
                entry["mean"] = None
            if entry["distinct"] <= MAX_LISTED_VALUES:
                values = run(
                    f"SELECT {q} AS value, count(*) AS n FROM {src} GROUP BY {q} ORDER BY count(*) DESC", t.datasource
                )
                entry["values"] = [[None if v["value"] is None else str(v["value"]), int(v["n"])] for v in values]
            cols[col] = entry
        tables[name] = {"rows": rows, "columns": cols}
    return {"tables": tables}


def load_value_index(harness: Path, target: Target, schema: Schema) -> dict[str, Any]:
    """The cached index, built on first use."""
    path = harness / INDEX_FILE
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    index = build_value_index(target, schema)
    path.write_text(json.dumps(index), encoding="utf-8")
    return index


@dataclass
class Match:
    """One place a number occurs in the data."""

    kind: str
    table: str
    column: str | None
    value: str | None
    found: float
    detail: str

    def line(self) -> str:
        """One line for the report."""
        where = self.table + (f".{self.column}" if self.column else "")
        val = f" = {self.value}" if self.value is not None else ""
        return f"- {self.kind}: {where}{val} -> {self.found:g} ({self.detail})"


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.05, 0.001 * abs(b))


def find(index: dict[str, Any], number: float, table: str | None = None) -> list[Match]:
    """Every place ``number`` occurs, most specific first (value counts before table sizes)."""
    out: list[Match] = []
    is_count = float(number).is_integer() and number >= 0
    for tname, t in index["tables"].items():
        if table and tname != table:
            continue
        if is_count and t["rows"] == number:
            out.append(Match("rows", tname, None, None, t["rows"], "rows in the table"))
        for col, c in t["columns"].items():
            if is_count and c["present"] == number and c["present"] != t["rows"]:
                out.append(Match("non-null", tname, col, None, c["present"], f"of {t['rows']} rows are not null"))
            if is_count and c["distinct"] == number and c["distinct"] > 1:
                out.append(Match("distinct", tname, col, None, c["distinct"], "distinct values"))
            if c.get("mean") is not None and not is_count and _close(c["mean"], number):
                out.append(Match("mean", tname, col, None, round(c["mean"], 4), "mean of the column"))
            for value, n in c.get("values") or []:
                if value is None:
                    continue
                if is_count and n == number:
                    out.append(Match("value count", tname, col, value, n, f"of {c['present']} non-null rows"))
                if c["present"] and (not is_count or number <= 100):
                    share = 100.0 * n / c["present"]
                    if _close(share, number) and not (is_count and n == number):
                        out.append(Match("value share %", tname, col, value, round(share, 3), f"{n} of {c['present']}"))
    order = {"value count": 0, "value share %": 1, "mean": 2, "non-null": 3, "distinct": 4, "rows": 5}
    out.sort(key=lambda m: (order[m.kind], m.table, m.column or ""))
    return out


def render_find(number: float, matches: list[Match]) -> str:
    """The report the agent reads."""
    if not matches:
        return (
            f"FIND {number:g}: no single column, value or table matches. The answer may need a filter on "
            "another column (an age limit, a non-null reading, a join) or a weighted sum.\n"
        )
    lines = [f"FIND {number:g}: {len(matches)} match(es). Each is a candidate, not a proof; test it with try."]
    lines += [m.line() for m in matches[:MAX_FIND_MATCHES]]
    if len(matches) > MAX_FIND_MATCHES:
        lines.append(f"… {len(matches) - MAX_FIND_MATCHES} more; pass a table to narrow")
    return "\n".join(lines) + "\n"


# ── Accepted state ──────────────────────────────────────────────────────


def init_accepted(harness: Path, ontology: str, r2rml: str, results: dict[str, dict[str, Any]]) -> None:
    """Start the accepted state at the input ontology and its per-question results."""
    d = harness / ACCEPTED_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / "ontology.ttl").write_text(ontology, encoding="utf-8")
    (d / "r2rml.ttl").write_text(r2rml, encoding="utf-8")
    (d / RESULTS_FILE).write_text(json.dumps(results, indent=2), encoding="utf-8")


def accepted(harness: Path) -> tuple[str, str]:
    """The ontology and R2RML of the last kept hypothesis (or the input)."""
    d = harness / ACCEPTED_DIR
    return (d / "ontology.ttl").read_text("utf-8"), (d / "r2rml.ttl").read_text("utf-8")


def accepted_results(harness: Path) -> dict[str, dict[str, Any]]:
    """``{qid: {"passed": bool, "sql": str}}`` for the accepted state."""
    return json.loads((harness / ACCEPTED_DIR / RESULTS_FILE).read_text("utf-8"))


BLANK_CHANGE = URIRef("urn:coa:gold-set:blank-node-change")


def changed_subjects(before: str, after: str) -> set[URIRef]:
    """IRIs whose triples differ between two Turtle documents (blank nodes compared structurally).

    A change under a blank node (an R2RML object map, say) has no IRI of its own; it is
    reported as ``BLANK_CHANGE``, which maps to no table, so every passing question is
    re-checked.
    """
    g1, g2 = Graph(), Graph()
    g1.parse(data=before, format="turtle")
    g2.parse(data=after, format="turtle")
    _, only_before, only_after = graph_diff(to_isomorphic(g1), to_isomorphic(g2))
    out: set[URIRef] = set()
    for s, _, _ in list(only_before) + list(only_after):
        out.add(s if isinstance(s, URIRef) else BLANK_CHANGE)
    return out


def touched_tables(subjects: set[URIRef], schema: Schema) -> set[str] | None:
    """The tables a change touches, or None when some changed subject maps to no table."""
    tables: set[str] = set()
    for s in subjects:
        term = schema.terms.get(s)
        if term is None:
            return None
        tables.add(term[0])
    return tables


def _reads(sql: str, tables: set[str]) -> bool:
    return any(re.search(rf"(?<![A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])", sql, re.I) for t in tables)


def guard_questions(results: dict[str, dict[str, Any]], tables: set[str] | None) -> list[str]:
    """Passing questions a change to ``tables`` could break (all passing ones when unknown)."""
    passing = [q for q, r in results.items() if r.get("passed")]
    if tables is None:
        return passing
    return [q for q in passing if _reads(results[q].get("sql") or "", tables)]


@dataclass
class Decision:
    """The outcome of one try."""

    hypothesis: str
    note: str
    tested: list[str]
    guarded: list[str]
    gained: list[str]
    lost: list[str]
    kept: bool
    invalid: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)

    @property
    def outcome(self) -> str:
        """kept, rolled back, or invalid (fix and try again)."""
        if self.invalid:
            return "invalid"
        return "kept" if self.kept else "rolled back"


def decide(
    before: dict[str, dict[str, Any]], after: dict[str, bool], tested: list[str], guarded: list[str]
) -> tuple[list[str], list[str], bool]:
    """Gained and lost questions, and whether the hypothesis is kept (net gain of at least one)."""
    asked = list(dict.fromkeys(tested + guarded))
    gained = [q for q in asked if after.get(q) and not before.get(q, {}).get("passed")]
    lost = [q for q in asked if before.get(q, {}).get("passed") and not after.get(q)]
    return gained, lost, len(gained) > len(lost)


def next_id(harness: Path) -> str:
    """H1, H2, … in the order tried."""
    return f"H{len(read_log(harness)) + 1}"


def read_log(harness: Path) -> list[dict[str, Any]]:
    """Every try, oldest first."""
    path = harness / LOG_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


def record(harness: Path, d: Decision, scores: dict[str, Any]) -> None:
    """Append one try to the hypothesis log."""
    with (harness / LOG_FILE).open("a", encoding="utf-8") as f:
        f.write(json.dumps({**asdict(d), "outcome": d.outcome, **scores}, default=str) + "\n")


def keep(harness: Path, ontology: str, r2rml: str, new_results: dict[str, dict[str, Any]]) -> None:
    """Make the tried candidate the accepted state."""
    d = harness / ACCEPTED_DIR
    (d / "ontology.ttl").write_text(ontology, encoding="utf-8")
    (d / "r2rml.ttl").write_text(r2rml, encoding="utf-8")
    results = accepted_results(harness)
    results.update(new_results)
    (d / RESULTS_FILE).write_text(json.dumps(results, indent=2), encoding="utf-8")


def roll_back(harness: Path, workspace: Path) -> None:
    """Put the accepted ontology back in the workspace."""
    d = harness / ACCEPTED_DIR
    for name in ("ontology.ttl", "r2rml.ttl"):
        shutil.copyfile(d / name, workspace / name)


def render_log(entries: list[dict[str, Any]]) -> str:
    """The hypothesis log as Markdown, for the report."""
    if not entries:
        return "No hypotheses were tried.\n"
    lines = ["| Id | Outcome | Gained | Lost | Hypothesis |", "|---|---|---|---|---|"]
    for e in entries:
        note = " ".join(str(e.get("note") or "").split())[:200].replace("|", "/")
        lines.append(
            f"| {e['hypothesis']} | {e['outcome']} | {', '.join(e['gained']) or '-'} | "
            f"{', '.join(e['lost']) or '-'} | {note} |"
        )
    kept = sum(1 for e in entries if e["outcome"] == "kept")
    lines += ["", f"{kept} of {len(entries)} hypotheses kept."]
    return "\n".join(lines) + "\n"


def parse_number(text: str) -> float:
    """A number the agent typed (thousands separators allowed)."""
    value = float(text.replace(",", ""))
    if not math.isfinite(value):
        raise ValueError(f"not a finite number: {text!r}")
    return value


_NOTE_LIMIT = 2000


def read_note(workspace: Path) -> str:
    """The agent's description of the hypothesis it is trying (``hypothesis.md``)."""
    path = workspace / HYPOTHESIS_NOTE
    return path.read_text(encoding="utf-8", errors="replace")[:_NOTE_LIMIT].strip() if path.exists() else ""


__all__ = [
    "Decision",
    "Match",
    "accepted",
    "accepted_results",
    "build_value_index",
    "changed_subjects",
    "decide",
    "find",
    "guard_questions",
    "init_accepted",
    "keep",
    "load_value_index",
    "next_id",
    "parse_number",
    "read_log",
    "read_note",
    "record",
    "render_find",
    "render_log",
    "roll_back",
    "touched_tables",
]
