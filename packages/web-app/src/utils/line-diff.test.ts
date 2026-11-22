// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { diffLines, sideBySide, type DiffOp } from "./line-diff";

/** Apply an edit script to `a`, using `b` for the added lines. */
function apply(a: string[], b: string[], ops: DiffOp[]): string[] {
  const out: string[] = [];
  for (const op of ops) {
    if (op.kind === "same") {
      expect(a[op.a]).toBe(b[op.b]);
      out.push(a[op.a]);
    } else if (op.kind === "add") out.push(b[op.b]);
  }
  return out;
}

function lcsLength(a: string[], b: string[]): number {
  const dp = Array.from({ length: a.length + 1 }, () =>
    new Array<number>(b.length + 1).fill(0),
  );
  for (let i = 1; i <= a.length; i++)
    for (let j = 1; j <= b.length; j++)
      dp[i][j] =
        a[i - 1] === b[j - 1]
          ? dp[i - 1][j - 1] + 1
          : Math.max(dp[i - 1][j], dp[i][j - 1]);
  return dp[a.length][b.length];
}

describe("diffLines", () => {
  const cases: Array<[string, string[], string[]]> = [
    ["both empty", [], []],
    ["identical", ["a", "b", "c"], ["a", "b", "c"]],
    ["all added", [], ["a", "b"]],
    ["all removed", ["a", "b"], []],
    ["one changed", ["a", "b", "c"], ["a", "x", "c"]],
    ["insert in middle", ["a", "c"], ["a", "b", "c"]],
    ["delete at ends", ["x", "a", "b", "y"], ["a", "b"]],
    ["reordered", ["a", "b", "c", "d"], ["d", "c", "b", "a"]],
    ["duplicates", ["a", "a", "b", "a"], ["a", "b", "a", "a", "a"]],
  ];
  it.each(cases)(
    "%s: rebuilds the new text with a minimal script",
    (_, a, b) => {
      const ops = diffLines(a, b);
      expect(apply(a, b, ops)).toEqual(b);
      // Minimal: the unchanged lines are a longest common subsequence.
      expect(ops.filter((o) => o.kind === "same")).toHaveLength(
        lcsLength(a, b),
      );
    },
  );

  it("matches the reference on random inputs", () => {
    let seed = 7;
    const rnd = () => (seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31;
    for (let n = 0; n < 200; n++) {
      const a = Array.from(
        { length: Math.floor(rnd() * 12) },
        () => "abc"[Math.floor(rnd() * 3)],
      );
      const b = Array.from(
        { length: Math.floor(rnd() * 12) },
        () => "abc"[Math.floor(rnd() * 3)],
      );
      const ops = diffLines(a, b);
      expect(apply(a, b, ops)).toEqual(b);
      expect(ops.filter((o) => o.kind === "same")).toHaveLength(
        lcsLength(a, b),
      );
    }
  });
});

describe("sideBySide", () => {
  it("pairs a replaced line and counts changes", () => {
    const { rows, added, removed } = sideBySide("a\nb\nc", "a\nB\nc");
    expect([added, removed]).toEqual([1, 1]);
    expect(rows).toEqual([
      {
        kind: "same",
        left: { line: 1, text: "a" },
        right: { line: 1, text: "a" },
      },
      {
        kind: "change",
        left: { line: 2, text: "b" },
        right: { line: 2, text: "B" },
      },
      {
        kind: "same",
        left: { line: 3, text: "c" },
        right: { line: 3, text: "c" },
      },
    ]);
  });

  it("leaves the other side empty for a pure addition", () => {
    const { rows } = sideBySide("a\nc", "a\nb\nc");
    expect(rows[1]).toEqual({
      kind: "change",
      left: null,
      right: { line: 2, text: "b" },
    });
  });

  it("collapses unchanged runs beyond the context", () => {
    const before = Array.from({ length: 20 }, (_, i) => `l${i}`).join("\n");
    const after = before.replace("l10", "L10");
    const { rows } = sideBySide(before, after, 2);
    expect(rows.map((r) => r.kind)).toEqual([
      "skip",
      "same",
      "same",
      "change",
      "same",
      "same",
      "skip",
    ]);
    expect(rows[0]).toEqual({ kind: "skip", count: 8 });
    expect(rows[6]).toEqual({ kind: "skip", count: 7 });
  });

  it("reports no changes for identical texts", () => {
    const { added, removed } = sideBySide("x\ny", "x\ny");
    expect(added + removed).toBe(0);
  });
});
