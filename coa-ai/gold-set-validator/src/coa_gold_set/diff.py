# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a candidate changed, and whether it smuggled gold answers into the ontology.

An agent that can see the expected answers can make a question pass by writing the
answer into a description ("the count is 15560"). The leak check rejects a candidate
whose ADDED literals contain a gold answer value or a stretch of a question's text.
Short numbers (fewer than three digits) are not checked: values such as ``1``, ``7``
or ``12`` are legitimately written as codes. The report lists every changed triple,
so a reviewer can judge the rest.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from rdflib import Graph, Literal
from rdflib.compare import graph_diff, to_isomorphic

from .gold_set import GoldQuestion, Match

_WORD_RE = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")
_THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
QUESTION_NGRAM = 6


@dataclass
class TripleDiff:
    """Triples added and removed, as N-Triples lines."""

    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    added_literals: list[str] = field(default_factory=list)


def diff_turtle(before: str, after: str) -> TripleDiff:
    """Triple-level difference between two Turtle documents (blank nodes canonicalized)."""
    g_before, g_after = Graph(), Graph()
    g_before.parse(data=before, format="turtle")
    g_after.parse(data=after, format="turtle")
    _, only_before, only_after = graph_diff(to_isomorphic(g_before), to_isomorphic(g_after))
    return TripleDiff(
        added=sorted(_nt(t) for t in only_after),
        removed=sorted(_nt(t) for t in only_before),
        added_literals=sorted({str(o) for _, _, o in only_after if isinstance(o, Literal)}),
    )


def _nt(triple: tuple[Any, Any, Any]) -> str:
    return " ".join(term.n3() for term in triple) + " ."


@dataclass
class Leak:
    """An added literal that carries gold-set content."""

    qid: str
    kind: str  # "answer" | "question"
    value: str
    literal: str


def normalize_text(text: str) -> str:
    """Lower-cased words of ``text`` joined by single spaces (the form the n-gram check compares)."""
    return " ".join(_WORD_RE.findall(_THOUSANDS_RE.sub("", text.casefold())))


def find_leaks(added_literals: list[str], questions: list[GoldQuestion], known_text: str = "") -> list[Leak]:
    """Added literals containing a gold answer value or a run of a question's words.

    A run of question words is ordinary domain vocabulary, not a leak, when it also
    occurs in ``known_text`` (the documents and the original ontology the agent was
    given: it could have copied it from there) or in two or more of the questions (a
    phrase the questions share, such as "told they have high blood pressure", names a
    concept rather than one question's wording). Expected answers are always checked.
    """
    leaks: list[Leak] = []
    known = normalize_text(known_text)
    shared = shared_phrases(questions)
    # Thousands separators are dropped so "15,560" is found as 15560.
    texts = [(lit, " ".join(_WORD_RE.findall(_THOUSANDS_RE.sub("", lit.casefold())))) for lit in added_literals]
    for q in questions:
        for value in _answer_values(q):
            needle = _needle(value)
            if needle is None:
                continue
            for lit, norm in texts:
                if re.search(rf"(?<![0-9a-z.]){re.escape(needle)}(?![0-9a-z])", norm):
                    leaks.append(Leak(q.id, "answer", str(value), lit[:200]))
        grams = _question_grams(q)
        for lit, norm in texts:
            if any(g in norm and g not in known and g not in shared for g in grams):
                leaks.append(Leak(q.id, "question", q.question[:120], lit[:200]))
    return leaks


def _question_grams(q: GoldQuestion) -> set[str]:
    words = _WORD_RE.findall(q.question.casefold())
    return {" ".join(words[i : i + QUESTION_NGRAM]) for i in range(len(words) - QUESTION_NGRAM + 1)}


def shared_phrases(questions: list[GoldQuestion]) -> set[str]:
    """Runs of QUESTION_NGRAM words that occur in two or more different questions."""
    seen: dict[str, int] = {}
    for q in questions:
        for g in _question_grams(q):
            seen[g] = seen.get(g, 0) + 1
    return {g for g, n in seen.items() if n >= 2}


def _answer_values(q: GoldQuestion) -> list[Any]:
    if q.match is Match.refusal or q.answer is None:
        return []
    if isinstance(q.answer, list):
        flat: list[Any] = []
        for item in q.answer:
            flat.extend(item if isinstance(item, list) else [item])
        return flat
    return [q.answer]


def _needle(value: Any) -> str | None:
    """The normalized text to search for, or None when the value is too short to check."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        text = f"{value:g}" if isinstance(value, float) else str(value)
        return text if len(re.sub(r"[^0-9]", "", text)) >= 3 else None
    words = _WORD_RE.findall(str(value).casefold())
    text = " ".join(words)
    # A one-word string answer ("female", "usa") is ordinary vocabulary; only
    # longer string answers are distinctive enough to count as a leak.
    return text if len(words) >= 3 else None
