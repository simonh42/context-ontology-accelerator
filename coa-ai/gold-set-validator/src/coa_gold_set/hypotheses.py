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
                   data: a table's row count, a column's non-null or distinct count,
                   the count or share of one value, a count above or below a
                   threshold, the count or share of a pair of codes, a code's count
                   above a threshold of a numeric column, a mean overall or for one
                   code. A match is a candidate grounding, never a proof.
``sql``            SQL first: run the read-only SELECT in ``query.sql`` against the
                   mapped tables and say which train answers its result matches, so
                   the agent can find the conditions and joins an answer needs and
                   then write down what they mean.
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
SESSION_FILE = "session.txt"  # the kiro-cli run in progress, written by the harness
MAX_LISTED_VALUES = 150  # values listed per column (and so threshold counts) up to this many distinct
CODE_MAX = 12  # a column with at most this many distinct values is treated as a code
MAX_PAIRS_PER_TABLE = 1500
MAX_MEAN_COLUMNS = 40
INDEX_CONCURRENCY = 8
MIN_COMBINATION_COUNT = 20  # below this, combinations match by coincidence too often to show
MIN_SHARE_BASE = 200  # a combination share needs at least this many rows behind it (small bases fit anything)
MAX_FIND_MATCHES = 40
# A decimal answer with more combination matches than this gets none shown: they are noise.
MAX_DECIMAL_COMBINATIONS = 5
_SINGLE_KINDS = ("value count", "value share %", "threshold", "mean", "non-null", "distinct", "rows")


# ── Value index (for find) ──────────────────────────────────────────────


def _numeric(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


async def _build_index(target: Target, schema: Schema) -> dict[str, Any]:
    executor = build_executor(target)
    dialect = target.dialect
    gate = asyncio.Semaphore(INDEX_CONCURRENCY)

    async def run(sql: str, datasource: str) -> list[dict[str, Any]]:
        async with gate:
            result = await executor.execute(
                sql, namespace=target.namespace or "", data_source_id=datasource, max_rows=10_000, timeout_seconds=60
            )
        return [dict(r) for r in result.rows]

    async def column(src: str, ds: str, col: str) -> tuple[str, dict[str, Any]]:
        q = _quote(col, dialect)
        agg = (await run(f"SELECT count({q}) AS present, count(DISTINCT {q}) AS d FROM {src}", ds))[0]
        entry: dict[str, Any] = {"present": int(agg["present"] or 0), "distinct": int(agg["d"] or 0)}
        try:
            mean = (await run(f"SELECT avg({q}) AS m FROM {src}", ds))[0]["m"]
            entry["mean"] = float(mean) if mean is not None else None
        except Exception:  # noqa: BLE001 — a text column has no mean
            entry["mean"] = None
        if entry["distinct"] <= MAX_LISTED_VALUES:
            values = await run(f"SELECT {q} AS value, count(*) AS n FROM {src} GROUP BY {q} ORDER BY count(*) DESC", ds)
            entry["values"] = [[None if v["value"] is None else str(v["value"]), int(v["n"])] for v in values]
        return col, entry

    async def pair(src: str, ds: str, a: str, b: str) -> list[Any]:
        qa, qb = _quote(a, dialect), _quote(b, dialect)
        rows = await run(f"SELECT {qa} AS a, {qb} AS b, count(*) AS n FROM {src} GROUP BY {qa}, {qb}", ds)
        cells = [
            [None if r["a"] is None else str(r["a"]), None if r["b"] is None else str(r["b"]), int(r["n"])]
            for r in rows
        ]
        return [a, b, cells]

    async def means(src: str, ds: str, a: str, numeric: list[str]) -> list[Any]:
        qa = _quote(a, dialect)
        avgs = ", ".join(f"avg({_quote(n, dialect)}) AS m{i}" for i, n in enumerate(numeric))
        rows = await run(f"SELECT {qa} AS a, {avgs} FROM {src} GROUP BY {qa}", ds)
        out = []
        for r in rows:
            if r["a"] is None:
                continue
            out.append(
                [
                    str(r["a"]),
                    {n: (float(r[f"m{i}"]) if r[f"m{i}"] is not None else None) for i, n in enumerate(numeric)},
                ]
            )
        return [a, out]

    tables: dict[str, Any] = {}
    for name, t in sorted(schema.tables.items()):
        src = _quote(name, dialect)
        rows = int((await run(f"SELECT count(*) AS n FROM {src}", t.datasource))[0]["n"])
        cols = dict(await asyncio.gather(*(column(src, t.datasource, c) for c in t.columns)))
        codes = [c for c, e in cols.items() if 1 < e["distinct"] <= CODE_MAX]
        ranged = [
            c for c, e in cols.items() if e.get("mean") is not None and CODE_MAX < e["distinct"] <= MAX_LISTED_VALUES
        ]
        numeric = [c for c, e in cols.items() if e.get("mean") is not None and e["distinct"] > CODE_MAX]
        wanted = [(a, b) for i, a in enumerate(codes) for b in codes[i + 1 :]] + [(a, b) for a in codes for b in ranged]
        pairs = await asyncio.gather(*(pair(src, t.datasource, a, b) for a, b in wanted[:MAX_PAIRS_PER_TABLE]))
        group_means = (
            await asyncio.gather(*(means(src, t.datasource, a, numeric[:MAX_MEAN_COLUMNS]) for a in codes))
            if numeric
            else []
        )
        tables[name] = {"rows": rows, "columns": cols, "pairs": list(pairs), "means": list(group_means)}
    return {"tables": tables}


def build_value_index(target: Target, schema: Schema) -> dict[str, Any]:
    """Per table: row count; per column: non-null and distinct counts, mean, value counts.

    For code columns (few distinct values) also the counts of every pair of codes, the
    counts of every code by each value of a ranged numeric column (for thresholds such
    as an age limit), and the mean of every numeric column for each code.
    """
    return asyncio.run(_build_index(target, schema))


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
    where: str  # the condition, e.g. "c1 = L1 AND age >= 18"
    found: float
    detail: str

    @property
    def column(self) -> str | None:
        """The first column the condition names (for single-column matches)."""
        head = self.where.split(" ", 1)[0]
        return head or None

    def line(self) -> str:
        """One line for the report."""
        if self.where.startswith("avg("):
            return f"- {self.kind}: {self.table}: {self.where} -> {self.found:g} ({self.detail})"
        where = f" WHERE {self.where}" if self.where else ""
        return f"- {self.kind}: {self.table}{where} -> {self.found:g} ({self.detail})"


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.05, 0.001 * abs(b))


# Most specific first; table sizes last.
_ORDER = [
    "value count",
    "value share %",
    "two codes",
    "code and threshold",
    "threshold",
    "share among code",
    "share above threshold",
    "mean",
    "mean for code",
    "non-null",
    "distinct",
    "rows",
]


def _single(tname: str, t: dict[str, Any], number: float, is_count: bool) -> list[Match]:
    out: list[Match] = []
    if is_count and t["rows"] == number:
        out.append(Match("rows", tname, "", t["rows"], "rows in the table"))
    for col, c in t["columns"].items():
        if is_count and c["present"] == number and c["present"] != t["rows"]:
            out.append(Match("non-null", tname, f"{col} IS NOT NULL", c["present"], f"of {t['rows']} rows"))
        if is_count and c["distinct"] == number and c["distinct"] > 1:
            out.append(Match("distinct", tname, col, c["distinct"], "distinct values"))
        if c.get("mean") is not None and not is_count and _close(c["mean"], number):
            out.append(Match("mean", tname, col, round(c["mean"], 4), "mean of the column"))
        values = [(v, n) for v, n in c.get("values") or [] if v is not None]
        for value, n in values:
            if is_count and n == number:
                out.append(Match("value count", tname, f"{col} = {value}", n, f"of {c['present']} non-null rows"))
            if c["present"] and (not is_count or number <= 100):
                share = 100.0 * n / c["present"]
                if _close(share, number) and not (is_count and n == number):
                    out.append(
                        Match("value share %", tname, f"{col} = {value}", round(share, 3), f"{n} of {c['present']}")
                    )
        numeric = sorted((x, n) for v, n in values if (x := _numeric(v)) is not None)
        if is_count and number >= MIN_COMBINATION_COUNT and len(numeric) > CODE_MAX:
            total = sum(n for _, n in numeric)
            below = 0
            for x, n in numeric:
                if total - below == number:
                    out.append(Match("threshold", tname, f"{col} >= {x:g}", number, f"of {total} non-null rows"))
                below += n
                if below == number:
                    out.append(Match("threshold", tname, f"{col} <= {x:g}", number, f"of {total} non-null rows"))
    return out


def _combinations(tname: str, t: dict[str, Any], number: float, is_count: bool) -> list[Match]:
    out: list[Match] = []
    combos_allowed = not is_count or number >= MIN_COMBINATION_COUNT
    if not combos_allowed:
        return out
    for a, b, cells in t.get("pairs") or []:
        b_is_code = 1 < t["columns"][b]["distinct"] <= CODE_MAX
        by_b: dict[str | None, dict[str | None, int]] = {}
        for va, vb, n in cells:
            by_b.setdefault(vb, {})[va] = n
        if b_is_code:
            by_a: dict[str | None, dict[str | None, int]] = {}
            for va, vb, n in cells:
                by_a.setdefault(va, {})[vb] = n
            for va, row in by_a.items():
                if va is None:
                    continue
                present = sum(n for vb, n in row.items() if vb is not None)
                for vb, n in row.items():
                    if vb is not None and present >= MIN_SHARE_BASE and (not is_count or number <= 100):
                        share = 100.0 * n / present
                        if _close(share, number):
                            out.append(
                                Match(
                                    "share among code",
                                    tname,
                                    f"{b} = {vb} AMONG {a} = {va}",
                                    round(share, 3),
                                    f"{n} of {present}",
                                )
                            )
            for vb, row in by_b.items():
                if vb is None:
                    continue
                present = sum(n for va, n in row.items() if va is not None)
                for va, n in row.items():
                    if va is None:
                        continue
                    if is_count and n == number:
                        out.append(
                            Match("two codes", tname, f"{a} = {va} AND {b} = {vb}", n, f"of {present} with {b} = {vb}")
                        )
                    if (
                        present >= MIN_SHARE_BASE
                        and (not is_count or number <= 100)
                        and _close(100.0 * n / present, number)
                    ):
                        out.append(
                            Match(
                                "share among code",
                                tname,
                                f"{a} = {va} AMONG {b} = {vb}",
                                round(100.0 * n / present, 3),
                                f"{n} of {present}",
                            )
                        )
            continue
        # b is a ranged numeric column: counts of each code of a above / below a threshold of b.
        xs = sorted((x, vb) for vb in by_b if (x := _numeric(vb)) is not None)
        codes_a = {va for row in by_b.values() for va in row if va is not None}
        for va in codes_a:
            counts = [(x, by_b[vb].get(va, 0)) for x, vb in xs]
            allrows = [(x, sum(n for k, n in by_b[vb].items() if k is not None)) for x, vb in xs]
            total = sum(n for _, n in counts)
            total_all = sum(n for _, n in allrows)
            below = below_all = 0
            for (x, n), (_, n_all) in zip(counts, allrows, strict=True):
                above, above_all = total - below, total_all - below_all
                if is_count and above == number:
                    out.append(
                        Match(
                            "code and threshold",
                            tname,
                            f"{a} = {va} AND {b} >= {x:g}",
                            above,
                            f"of {above_all} with {b} >= {x:g}",
                        )
                    )
                if (
                    above_all >= MIN_SHARE_BASE
                    and (not is_count or number <= 100)
                    and _close(100.0 * above / above_all, number)
                ):
                    out.append(
                        Match(
                            "share above threshold",
                            tname,
                            f"{a} = {va} AMONG {b} >= {x:g}",
                            round(100.0 * above / above_all, 3),
                            f"{above} of {above_all}",
                        )
                    )
                below += n
                below_all += n_all
                if is_count and below == number:
                    out.append(
                        Match(
                            "code and threshold",
                            tname,
                            f"{a} = {va} AND {b} <= {x:g}",
                            below,
                            f"of {below_all} with {b} <= {x:g}",
                        )
                    )
    if not is_count:
        for a, groups in t.get("means") or []:
            for va, cols in groups:
                for col, m in cols.items():
                    if m is not None and _close(m, number):
                        out.append(
                            Match(
                                "mean for code",
                                tname,
                                f"avg({col}) WHERE {a} = {va}",
                                round(m, 4),
                                "mean for that code",
                            )
                        )
    return out


def find(index: dict[str, Any], number: float, table: str | None = None) -> list[Match]:
    """Every place ``number`` occurs, most specific first."""
    out: list[Match] = []
    is_count = float(number).is_integer() and number >= 0
    for tname, t in index["tables"].items():
        if table and tname != table:
            continue
        out += _single(tname, t, number, is_count)
        out += _combinations(tname, t, number, is_count)
    out.sort(key=lambda m: (_ORDER.index(m.kind), m.table, m.where))
    return out


def render_find(number: float, matches: list[Match]) -> str:
    """The report the agent reads."""
    if not matches:
        hint = (
            " Counts below 20 are not searched in combinations (too many coincidences)."
            if float(number).is_integer() and number < MIN_COMBINATION_COUNT
            else ""
        )
        return (
            f"FIND {number:g}: no single column, value, pair of codes, threshold or group mean matches.{hint} "
            "The answer may need a join, a weighted sum or several conditions: write candidate SQL in "
            "query.sql and run `sql` to test it.\n"
        )
    singles = [m for m in matches if m.kind in _SINGLE_KINDS]
    combos = [m for m in matches if m.kind not in _SINGLE_KINDS]
    suppressed = 0
    if not float(number).is_integer() and len(combos) > MAX_DECIMAL_COMBINATIONS:
        # A one-decimal share or mean is hit by chance among thousands of code combinations.
        suppressed, combos = len(combos), []
    shown = singles + combos
    if not shown:
        return (
            f"FIND {number:g}: no single column, value or threshold matches, and {suppressed} combination "
            "matches were left out as likely coincidences (too many to be informative). The answer probably needs "
            "a join, several conditions or a weighted sum: write candidate SQL in query.sql and run `sql`.\n"
        )
    lines = [
        f"FIND {number:g}: {len(shown)} match(es), {len(combos)} of them combinations. Each is a "
        "candidate, not a proof: the more matches, the likelier a coincidence. Prefer one that other answers "
        "agree with, and test it with try."
    ]
    if suppressed:
        lines.append(f"({suppressed} combination matches left out as likely coincidences; use `sql` to test one.)")
    lines += [m.line() for m in shown[:MAX_FIND_MATCHES]]
    if len(shown) > MAX_FIND_MATCHES:
        lines.append(f"… {len(shown) - MAX_FIND_MATCHES} more; pass a table to narrow")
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


def current_session(harness: Path) -> int | None:
    """The number of the kiro-cli run in progress, when the harness recorded one."""
    try:
        return int((harness / SESSION_FILE).read_text("utf-8").strip())
    except (OSError, ValueError):
        return None


def set_session(harness: Path, number: int) -> None:
    """Record which kiro-cli run is in progress, so each try is filed under it."""
    (harness / SESSION_FILE).write_text(str(number), encoding="utf-8")


def record(harness: Path, d: Decision, scores: dict[str, Any]) -> None:
    """Append one try to the hypothesis log, with the run it belongs to and when it was decided."""
    from datetime import UTC, datetime

    entry = {
        **asdict(d),
        "outcome": d.outcome,
        "session": current_session(harness),
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        **scores,
    }
    with (harness / LOG_FILE).open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "\n")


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
