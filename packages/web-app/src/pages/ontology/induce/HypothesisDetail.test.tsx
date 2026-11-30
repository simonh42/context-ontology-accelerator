// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  citedSourceKinds,
  HypothesisNote,
  notePreview,
  stripNoteHeading,
} from "./HypothesisDetail";

const NOTE =
  "# Hypotheses H1: fct_lnzo5 is the 2017-March 2020 participant demographics table (one row per person); " +
  "its columns hold age (cpv, years, 80 = 80+), sex (W4 female), race (wtz) and weights (lmvm interview). " +
  "Grounded by sql:S3, S4";

describe("notePreview", () => {
  it("keeps a short note and cuts a long one at a word", () => {
    expect(notePreview("short note")).toBe("short note");
    const cut = notePreview(NOTE, 40);
    expect(cut.endsWith("…")).toBe(true);
    expect(cut.length).toBeLessThanOrEqual(41);
    expect(NOTE.startsWith(cut.slice(0, -1))).toBe(true);
  });
});

describe("stripNoteHeading", () => {
  it("removes the agent's own hypothesis number and keeps the rest", () => {
    expect(
      stripNoteHeading("# Hypothesis H1 (full rewrite) The warehouse"),
    ).toBe("(full rewrite) The warehouse");
    expect(stripNoteHeading("# Hypotheses H12: fct is a table")).toBe(
      "fct is a table",
    );
    expect(stripNoteHeading("fct is a table")).toBe("fct is a table");
  });
});

describe("citedSourceKinds", () => {
  it("finds the kinds of source a note cites", () => {
    expect(citedSourceKinds(NOTE)).toEqual(["sql"]);
    expect(citedSourceKinds("profile:t.c and doc:t.md, check:q1")).toEqual([
      "profile",
      "doc",
      "check",
    ]);
    expect(citedSourceKinds("no sources")).toEqual([]);
  });
});

describe("HypothesisNote", () => {
  it("shows the start of the note and opens the whole note with its explanation", () => {
    render(
      <HypothesisNote
        hypothesis={{
          id: "H1",
          outcome: "kept",
          note: NOTE,
          wave: 2,
          score: 62,
          baseScore: 60,
          confirmScore: 61,
          confirmBaseScore: 59,
          gained: ["q2"],
          changed: ["FctLnzo5", "fct_lnzo5_cpv"],
          changedCount: 5,
        }}
      />,
    );
    expect(screen.queryByText("Hypothesis H1")).toBeNull();
    fireEvent.click(screen.getByText("[see more]"));
    expect(screen.getByText("Hypothesis H1")).toBeTruthy();
    expect(screen.getByText(stripNoteHeading(NOTE))).toBeTruthy();
    expect(screen.getByText(/is a SELECT the agent ran/)).toBeTruthy();
    expect(screen.getByText(/FctLnzo5, fct_lnzo5_cpv/)).toBeTruthy();
    expect(screen.getByText(/and 3 more/)).toBeTruthy();
    expect(screen.getByText(/the best hypothesis of its wave/)).toBeTruthy();
    expect(
      screen.getByText(
        /Wave 2: it answered 62 .* answered 60\. Re-scored: 61 against 59\./,
      ),
    ).toBeTruthy();
    expect(screen.getByText(/Gained: q2\. Lost: none\./)).toBeTruthy();
  });

  it("explains an outranked hypothesis", () => {
    render(
      <HypothesisNote
        hypothesis={{
          id: "H3",
          outcome: "outranked",
          note: "x",
          wave: 1,
          score: 58,
          baseScore: 60,
        }}
      />,
    );
    fireEvent.click(screen.getByText("[see more]"));
    expect(
      screen.getByText(/another hypothesis in the same wave scored higher/),
    ).toBeTruthy();
  });

  it("explains an invalid hypothesis and lists its problems", () => {
    render(
      <HypothesisNote
        hypothesis={{
          id: "H2",
          outcome: "invalid",
          note: "x",
          problems: ["leak: answer of q2 in '15560 rows'"],
        }}
      />,
    );
    fireEvent.click(screen.getByText("[see more]"));
    expect(screen.getByText(/it failed a check/)).toBeTruthy();
    expect(screen.getByText("leak: answer of q2 in '15560 rows'")).toBeTruthy();
    expect(
      screen.getByText(/the citations are in the ontology itself/),
    ).toBeTruthy();
  });
});
