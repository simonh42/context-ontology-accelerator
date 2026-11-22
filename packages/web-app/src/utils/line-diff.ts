// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Line diff (Myers' O(ND) algorithm) and its side-by-side layout. Fast when the
 * two texts are mostly alike, which is the case it is used for: an agent's edits
 * to an ontology file.
 */

export type DiffOp =
  | { kind: "same"; a: number; b: number }
  | { kind: "del"; a: number }
  | { kind: "add"; b: number };

/** The edit script turning `a` into `b`, as line operations in order. */
export function diffLines(a: string[], b: string[]): DiffOp[] {
  const n = a.length;
  const m = b.length;
  const max = n + m;
  const offset = max;
  // v[offset + k] = furthest x reached on diagonal k; trace[d] = v before step d.
  const v = new Int32Array(2 * max + 2);
  const trace: Int32Array[] = [];
  const down = (vv: Int32Array, d: number, k: number) =>
    k === -d || (k !== d && vv[offset + k - 1] < vv[offset + k + 1]);
  search: for (let d = 0; d <= max; d++) {
    trace.push(v.slice());
    for (let k = -d; k <= d; k += 2) {
      let x = down(v, d, k) ? v[offset + k + 1] : v[offset + k - 1] + 1;
      let y = x - k;
      while (x < n && y < m && a[x] === b[y]) {
        x++;
        y++;
      }
      v[offset + k] = x;
      if (x >= n && y >= m) break search;
    }
  }
  // Walk back from (n, m) through each step's snapshot.
  const ops: DiffOp[] = [];
  let x = n;
  let y = m;
  for (let d = trace.length - 1; d >= 0; d--) {
    const tv = trace[d];
    const k = x - y;
    const prevK = down(tv, d, k) ? k + 1 : k - 1;
    const prevX = tv[offset + prevK];
    const prevY = prevX - prevK;
    while (x > prevX && y > prevY) {
      x--;
      y--;
      ops.push({ kind: "same", a: x, b: y });
    }
    if (d > 0) {
      if (x === prevX) ops.push({ kind: "add", b: prevY });
      else ops.push({ kind: "del", a: prevX });
    }
    x = prevX;
    y = prevY;
  }
  return ops.reverse();
}

export interface DiffCell {
  /** 1-based line number in its file. */
  line: number;
  text: string;
}

export type SideBySideRow =
  | {
      kind: "same" | "change";
      left: DiffCell | null;
      right: DiffCell | null;
    }
  | { kind: "skip"; count: number };

/**
 * Pair the edit script into rows: unchanged lines side by side, each run of
 * deletions beside the run of additions that replaced it, and unchanged runs
 * longer than `2 * context` lines collapsed to a `skip` row.
 */
export function sideBySide(
  before: string,
  after: string,
  context = 3,
): { rows: SideBySideRow[]; added: number; removed: number } {
  const a = before.split("\n");
  const b = after.split("\n");
  const ops = diffLines(a, b);
  const full: Array<Exclude<SideBySideRow, { kind: "skip" }>> = [];
  let added = 0;
  let removed = 0;
  for (let i = 0; i < ops.length; ) {
    const op = ops[i];
    if (op.kind === "same") {
      full.push({
        kind: "same",
        left: { line: op.a + 1, text: a[op.a] },
        right: { line: op.b + 1, text: b[op.b] },
      });
      i++;
      continue;
    }
    const dels: number[] = [];
    const adds: number[] = [];
    while (i < ops.length && ops[i].kind !== "same") {
      const o = ops[i];
      if (o.kind === "del") dels.push(o.a);
      else if (o.kind === "add") adds.push(o.b);
      i++;
    }
    removed += dels.length;
    added += adds.length;
    for (let j = 0; j < Math.max(dels.length, adds.length); j++) {
      full.push({
        kind: "change",
        left: j < dels.length ? { line: dels[j] + 1, text: a[dels[j]] } : null,
        right: j < adds.length ? { line: adds[j] + 1, text: b[adds[j]] } : null,
      });
    }
  }
  // Keep `context` unchanged rows around each change; collapse the rest.
  const keep = full.map((r) => r.kind === "change");
  full.forEach((r, i) => {
    if (r.kind !== "change") return;
    for (
      let j = Math.max(0, i - context);
      j <= Math.min(full.length - 1, i + context);
      j++
    )
      keep[j] = true;
  });
  const rows: SideBySideRow[] = [];
  let skipped = 0;
  full.forEach((r, i) => {
    if (keep[i]) {
      if (skipped) rows.push({ kind: "skip", count: skipped });
      skipped = 0;
      rows.push(r);
    } else skipped++;
  });
  if (skipped) rows.push({ kind: "skip", count: skipped });
  return { rows, added, removed };
}
