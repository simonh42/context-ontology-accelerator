# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Where a Turtle file describes the same subject in more than one statement.

Turtle allows ``ind:PDemo a owl:Class ; rdfs:label "p_demo" .`` and, further down,
``ind:PDemo rdfs:comment "..." .``: one class, two statements. An agent that appends
a new statement instead of editing the existing one leaves the file harder to read
and review (the console lists each statement of a class separately), so the checker
names such subjects and asks for the edit in place. It never rejects a candidate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_PREFIX_RE = re.compile(r"^(?:@prefix|PREFIX)\s+([A-Za-z0-9_.-]*):\s*<([^>]*)>", re.IGNORECASE)
_SUBJECT_RE = re.compile(r"^(<[^>]*>|[^\s;,()[\]]+)")


@dataclass
class SplitSubject:
    """A subject written in more than one top-level statement."""

    subject: str
    lines: list[int]


def _statements(turtle: str) -> list[tuple[int, str]]:
    """Top-level statements with the 1-based line each starts on.

    A statement ends at a ``.`` followed by whitespace or the end of the text,
    outside strings (short and long), IRIs, comments and ``[ ]`` / ``( )``.
    """
    out: list[tuple[int, str]] = []
    i, n, depth, line = 0, len(turtle), 0, 1
    start, start_line = None, 1
    while i < n:
        c = turtle[i]
        if c == "\n":
            line += 1
        if start is None and not c.isspace() and c != "#":
            start, start_line = i, line
        if c == "#":
            end = turtle.find("\n", i)
            i = n if end < 0 else end
            continue
        if c == "<" and start is not None:
            end = turtle.find(">", i + 1)
            if end >= 0 and "\n" not in turtle[i:end]:
                i = end + 1
                continue
        if c in "\"'":
            quote = c * 3 if turtle.startswith(c * 3, i) else c
            j = i + len(quote)
            while j < n:
                if turtle[j] == "\\":
                    j += 2
                    continue
                if turtle.startswith(quote, j):
                    break
                j += 1
            line += turtle.count("\n", i, j)
            i = j + len(quote)
            continue
        if c in "[(":
            depth += 1
        elif c in "])":
            depth = max(0, depth - 1)
        elif c == "." and depth == 0 and start is not None and (i + 1 >= n or turtle[i + 1].isspace()):
            out.append((start_line, turtle[start : i + 1].strip()))
            start = None
        i += 1
    if start is not None and turtle[start:].strip():
        out.append((start_line, turtle[start:].strip()))
    return out


def split_subjects(turtle: str) -> list[SplitSubject]:
    """Subjects of more than one top-level statement, in file order (prefixed names expanded)."""
    prefixes: dict[str, str] = {}
    seen: dict[str, tuple[str, list[int]]] = {}
    for line, statement in _statements(turtle):
        decl = _PREFIX_RE.match(statement)
        if decl:
            prefixes[decl.group(1)] = decl.group(2)
            continue
        if re.match(r"^(?:@base|BASE)\b", statement, re.IGNORECASE):
            continue
        token = _SUBJECT_RE.match(statement)
        if not token or token.group(1).startswith("["):
            continue  # a blank-node subject is a different node each time
        subject = token.group(1)
        key = subject[1:-1] if subject.startswith("<") else _expand(subject, prefixes)
        seen.setdefault(key, (subject, []))[1].append(line)
    return [SplitSubject(subject, lines) for subject, lines in seen.values() if len(lines) > 1]


def _expand(name: str, prefixes: dict[str, str]) -> str:
    prefix, colon, local = name.partition(":")
    if colon and prefix in prefixes:
        return prefixes[prefix] + local
    return name
