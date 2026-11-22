# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The gold set: questions with known answers, loaded from YAML."""

from __future__ import annotations

import re
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Match(StrEnum):
    """How an answer is scored (see :mod:`coa_gold_set.scoring`)."""

    exact = "exact"
    number = "number"
    set = "set"
    rows = "rows"
    refusal = "refusal"


class Split(StrEnum):
    """``train`` questions are shown to the agent; ``holdout`` questions never are."""

    train = "train"
    holdout = "holdout"


class GoldQuestion(BaseModel):
    """One question and its expected answer."""

    model_config = ConfigDict(extra="forbid")

    id: str
    question: str = Field(min_length=1, max_length=2000)
    answer: Any = None
    match: Match = Match.exact
    tolerance: float = Field(default=0.0, ge=0.0)
    reference_sql: str | None = None
    split: Split = Split.train
    notes: str | None = None

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if not _ID_RE.match(value):
            raise ValueError("id must be 1-64 letters, digits, '_' or '-'")
        return value

    @model_validator(mode="after")
    def _answer_matches_kind(self) -> GoldQuestion:
        if self.match is Match.refusal:
            if self.answer is not None:
                raise ValueError(f"{self.id}: a refusal question takes no answer")
            return self
        if self.answer is None:
            raise ValueError(f"{self.id}: answer is required for match '{self.match}'")
        if self.match is Match.number and not _is_number(self.answer):
            raise ValueError(f"{self.id}: match 'number' needs a numeric answer")
        if self.match in (Match.set, Match.rows) and not isinstance(self.answer, list):
            raise ValueError(f"{self.id}: match '{self.match}' needs a list answer")
        if self.match is Match.rows and not all(isinstance(r, list) for r in self.answer):
            raise ValueError(f"{self.id}: match 'rows' needs a list of rows (lists)")
        return self

    def for_agent(self) -> dict[str, Any]:
        """What the agent may see: the question and answer, never the reference SQL or notes."""
        view: dict[str, Any] = {"id": self.id, "question": self.question, "match": self.match.value}
        if self.match is not Match.refusal:
            view["expected_answer"] = self.answer
        if self.tolerance:
            view["tolerance"] = self.tolerance
        return view


class GoldSet(BaseModel):
    """A named list of gold questions."""

    model_config = ConfigDict(extra="forbid")

    version: int = 1
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    questions: list[GoldQuestion] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> GoldSet:
        seen: set[str] = set()
        for q in self.questions:
            if q.id in seen:
                raise ValueError(f"duplicate question id {q.id!r}")
            seen.add(q.id)
        if self.version != 1:
            raise ValueError(f"unsupported gold set version {self.version}")
        return self

    @property
    def train(self) -> list[GoldQuestion]:
        """Questions the agent tunes against."""
        return [q for q in self.questions if q.split is Split.train]

    @property
    def holdout(self) -> list[GoldQuestion]:
        """Questions kept from the agent; their accuracy is the real result."""
        return [q for q in self.questions if q.split is Split.holdout]

    def by_id(self, qid: str) -> GoldQuestion:
        """The question with this id."""
        for q in self.questions:
            if q.id == qid:
                return q
        raise KeyError(qid)


def load_gold_set(path: str | Path) -> GoldSet:
    """Parse and validate a gold set YAML file."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: a gold set is a YAML mapping")
    return GoldSet.model_validate(data)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
