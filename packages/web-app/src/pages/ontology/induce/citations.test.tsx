// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  CitationProvider,
  CitedText,
  CitedTurtle,
  parseEvidence,
  resolveCitation,
  splitCitations,
} from "./citations";

const LOG = parseEvidence(
  [
    JSON.stringify({
      kind: "sql",
      id: "S9",
      sql: "SELECT count(*) AS n FROM dw_pwxng8 WHERE f2850 = '9'",
      tables: ["dw_pwxng8"],
      columns: ["f2850"],
      result_columns: ["n"],
      rows: [[3597]],
      row_count: 1,
      matches: ["q1"],
    }),
    "not json",
    JSON.stringify({
      kind: "profile",
      table: "fct_lnzo5",
      columns: [],
      text: "PROFILE fct_lnzo5\nrows: 15560",
    }),
    JSON.stringify({
      kind: "profile",
      table: "fct_lnzo5",
      columns: ["cpv"],
      text: "PROFILE fct_lnzo5 cpv only",
    }),
  ].join("\n"),
);

describe("parseEvidence and resolveCitation", () => {
  it("indexes queries by id and finds the latest profile covering a column", () => {
    expect(LOG.queries.size).toBe(1);
    expect(resolveCitation("sql:S9", LOG)?.sql).toContain("f2850");
    expect(resolveCitation("sql:S99", LOG)).toBeUndefined();
    expect(resolveCitation("profile:fct_lnzo5.cpv", LOG)?.text).toBe(
      "PROFILE fct_lnzo5 cpv only",
    );
    expect(resolveCitation("profile:fct_lnzo5.lmvm", LOG)?.text).toContain(
      "rows: 15560",
    );
    expect(resolveCitation("profile:fct_lnzo5", LOG)?.text).toBe(
      "PROFILE fct_lnzo5 cpv only",
    );
    expect(resolveCitation("check:q1", LOG)).toBeUndefined();
    expect(resolveCitation("sql:S9", null)).toBeUndefined();
  });
});

describe("splitCitations", () => {
  it("links each query of a list and each profile", () => {
    const parts = splitCitations("Grounded by sql:S3, S4 and profile:t.c.");
    expect(
      parts.filter((p) => p.citation).map((p) => [p.text, p.citation]),
    ).toEqual([
      ["sql:S3", "sql:S3"],
      ["S4", "sql:S4"],
      ["profile:t.c", "profile:t.c"],
    ]);
    expect(parts.map((p) => p.text).join("")).toBe(
      "Grounded by sql:S3, S4 and profile:t.c.",
    );
  });
});

describe("CitedText", () => {
  it("is plain text outside a provider", () => {
    render(<CitedText text="see sql:S9" />);
    expect(screen.getByText("see sql:S9")).toBeTruthy();
  });

  it("opens the cited query with its result and matched answers", () => {
    render(
      <CitationProvider log={LOG}>
        <CitedText text="see sql:S9" />
      </CitationProvider>,
    );
    fireEvent.click(screen.getByText("sql:S9"));
    expect(
      screen.getByText("SELECT count(*) AS n FROM dw_pwxng8 WHERE f2850 = '9'"),
    ).toBeTruthy();
    expect(screen.getByText("3597")).toBeTruthy();
    expect(screen.getByText(/matches the expected answer of: q1/)).toBeTruthy();
  });

  it("says when the job kept no query log", () => {
    render(
      <CitationProvider log={null}>
        <CitedText text="see sql:S9" />
      </CitationProvider>,
    );
    fireEvent.click(screen.getByText("sql:S9"));
    expect(
      screen.getByText(
        /query log of the job that wrote this citation is not available/,
      ),
    ).toBeTruthy();
  });
});

describe("CitedTurtle", () => {
  it("turns citation literals into links that open the citation", () => {
    const turtle =
      'ind:x rdfs:comment "9 = yes" ;\n    scl:evidence "sql:S9", "profile:fct_lnzo5.cpv" .';
    const { container } = render(
      <CitationProvider log={LOG}>
        <CitedTurtle>{turtle}</CitedTurtle>
      </CitationProvider>,
    );
    const links = container.querySelectorAll("a[data-citation]");
    expect([...links].map((a) => a.getAttribute("data-citation"))).toEqual([
      "sql:S9",
      "profile:fct_lnzo5.cpv",
    ]);
    expect(container.querySelector('a[data-citation="9 = yes"]')).toBeNull();
    fireEvent.click(links[1]);
    expect(screen.getByText("PROFILE fct_lnzo5 cpv only")).toBeTruthy();
  });

  it("has no links outside a provider", () => {
    const { container } = render(
      <CitedTurtle>{'scl:evidence "sql:S9" .'}</CitedTurtle>,
    );
    expect(container.querySelectorAll("a[data-citation]")).toHaveLength(0);
  });
});
