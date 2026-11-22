// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useMemo } from "react";
import { sideBySide, type DiffCell } from "@utils/line-diff";
import { useAppI18n } from "../i18n/LocaleProvider";

// Same dark code palette as TurtleHighlight, so the two read alike.
const BG = "#1e293b";
const FG = "#e2e8f0";
const BORDER = "#334155";
const MUTED = "#94a3b8";
const REMOVED = "rgba(248, 113, 113, 0.22)";
const ADDED = "rgba(74, 222, 128, 0.20)";
const EMPTY = "rgba(148, 163, 184, 0.08)";

const MONO: React.CSSProperties = {
  fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
  fontSize: 12,
  lineHeight: 1.5,
};

function Cell({
  cell,
  changed,
  side,
}: {
  cell: DiffCell | null;
  changed: boolean;
  side: "left" | "right";
}) {
  const background = !cell
    ? EMPTY
    : changed
      ? side === "left"
        ? REMOVED
        : ADDED
      : undefined;
  return (
    <>
      <td
        style={{
          ...MONO,
          color: MUTED,
          textAlign: "right",
          padding: "0 8px",
          userSelect: "none",
          background,
          borderLeft: side === "right" ? `1px solid ${BORDER}` : undefined,
          verticalAlign: "top",
          width: "3.5em",
        }}
      >
        {cell?.line ?? ""}
      </td>
      <td
        style={{
          ...MONO,
          whiteSpace: "pre-wrap",
          wordBreak: "break-all",
          padding: "0 8px",
          background,
          verticalAlign: "top",
          width: "50%",
        }}
      >
        {cell ? (changed ? (side === "left" ? "− " : "+ ") : "  ") : ""}
        {cell?.text ?? ""}
      </td>
    </>
  );
}

/**
 * Two files side by side: removed lines on the left in red, added lines on the
 * right in green, unchanged runs collapsed to a count.
 */
export function SideBySideDiff({
  before,
  after,
  beforeLabel,
  afterLabel,
  context = 3,
}: {
  before: string;
  after: string;
  beforeLabel: string;
  afterLabel: string;
  context?: number;
}) {
  const { t } = useAppI18n();
  const { rows, added, removed } = useMemo(
    () => sideBySide(before, after, context),
    [before, after, context],
  );
  const header: React.CSSProperties = {
    ...MONO,
    textAlign: "left",
    padding: "6px 8px",
    color: MUTED,
    borderBottom: `1px solid ${BORDER}`,
  };
  return (
    <div
      style={{
        background: BG,
        color: FG,
        border: `1px solid ${BORDER}`,
        borderRadius: 4,
        maxHeight: 600,
        overflow: "auto",
      }}
    >
      <table
        style={{
          width: "100%",
          borderCollapse: "collapse",
          tableLayout: "fixed",
        }}
        aria-label={t("Side-by-side diff")}
      >
        <thead>
          <tr>
            <th colSpan={2} style={header}>
              {beforeLabel}
            </th>
            <th
              colSpan={2}
              style={{ ...header, borderLeft: `1px solid ${BORDER}` }}
            >
              {afterLabel}
            </th>
          </tr>
        </thead>
        <tbody>
          {added + removed === 0 && (
            <tr>
              <td colSpan={4} style={{ ...MONO, padding: 8, color: MUTED }}>
                {t("No changes")}
              </td>
            </tr>
          )}
          {added + removed > 0 &&
            rows.map((row, i) =>
              row.kind === "skip" ? (
                <tr key={i}>
                  <td
                    colSpan={4}
                    style={{
                      ...MONO,
                      color: MUTED,
                      padding: "2px 8px",
                      background: EMPTY,
                      textAlign: "center",
                    }}
                  >
                    {t("{count} unchanged lines", { count: row.count })}
                  </td>
                </tr>
              ) : (
                <tr key={i}>
                  <Cell
                    cell={row.left}
                    changed={row.kind === "change"}
                    side="left"
                  />
                  <Cell
                    cell={row.right}
                    changed={row.kind === "change"}
                    side="right"
                  />
                </tr>
              ),
            )}
        </tbody>
      </table>
    </div>
  );
}
