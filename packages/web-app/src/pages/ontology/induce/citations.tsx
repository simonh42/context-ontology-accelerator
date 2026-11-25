// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Evidence citations: what `scl:evidence "sql:S9"` and `"profile:t.c"` point to.
 *
 * A Validate via Gold Set job saves the queries and data profiles its agent ran
 * (evidence.jsonl). The proposal page loads that log once per job and puts it in
 * a context; any citation shown on the page (in the Turtle, in a hypothesis note)
 * becomes a link that opens the query or profile it names.
 */
import {
  createContext,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import { TurtleHighlight } from "@components/TurtleHighlight";
import { useAppI18n } from "../../../i18n/LocaleProvider";

/** One logged query (`kind: "sql"`) or data profile (`kind: "profile"`). */
export interface EvidenceEntry {
  kind: "sql" | "profile";
  /** S1, S2, … for a query. */
  id?: string;
  sql?: string;
  /** For a profile: the table and the columns asked for (all when empty). */
  table?: string;
  tables?: string[];
  columns?: string[];
  result_columns?: string[];
  rows?: unknown[][];
  row_count?: number;
  cut?: boolean;
  /** Train questions whose expected answer the query's result reproduced. */
  matches?: string[];
  /** What the agent was shown. */
  text?: string;
}

export interface EvidenceLog {
  queries: Map<string, EvidenceEntry>;
  profiles: EvidenceEntry[];
}

/** Parse evidence.jsonl, skipping lines that are not JSON. */
export function parseEvidence(jsonl: string): EvidenceLog {
  const queries = new Map<string, EvidenceEntry>();
  const profiles: EvidenceEntry[] = [];
  for (const line of jsonl.split("\n")) {
    if (!line.trim()) continue;
    let entry: EvidenceEntry;
    try {
      entry = JSON.parse(line) as EvidenceEntry;
    } catch {
      continue;
    }
    if (entry.kind === "sql" && entry.id) queries.set(entry.id, entry);
    else if (entry.kind === "profile") profiles.push(entry);
  }
  return { queries, profiles };
}

/** The logged entry a citation names, or undefined (unknown, or a kind with nothing logged). */
export function resolveCitation(
  citation: string,
  log: EvidenceLog | null,
): EvidenceEntry | undefined {
  if (!log) return undefined;
  const [kind, ...rest] = citation.split(":");
  const ref = rest.join(":").trim();
  if (kind === "sql") return log.queries.get(ref);
  if (kind === "profile") {
    const [table, column] = ref.split(".");
    // The latest profile of that table that covers the column (a whole-table profile covers all).
    for (let i = log.profiles.length - 1; i >= 0; i--) {
      const p = log.profiles[i];
      if (p.table !== table) continue;
      if (!column || !p.columns?.length || p.columns.includes(column)) return p;
    }
  }
  return undefined;
}

// sql:S3 / sql:S3, S4, S5 / profile:table / profile:table.column
const CITATION_RE =
  /\b(sql:S\d+(?:\s*,\s*S\d+)*|profile:[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)?)/g;

/** Split text into plain parts and citations (`sql:S3, S4` gives sql:S3 and sql:S4). */
export function splitCitations(
  text: string,
): Array<{ text: string; citation?: string }> {
  const out: Array<{ text: string; citation?: string }> = [];
  let last = 0;
  for (const m of text.matchAll(CITATION_RE)) {
    const start = m.index ?? 0;
    if (start > last) out.push({ text: text.slice(last, start) });
    const found = m[0];
    if (found.startsWith("sql:")) {
      // Keep the separators as plain text between the query links.
      const parts = found.slice(4).split(/(\s*,\s*)/);
      parts.forEach((p, i) => {
        if (i % 2 === 1) out.push({ text: p });
        else out.push({ text: i === 0 ? `sql:${p}` : p, citation: `sql:${p}` });
      });
    } else {
      out.push({ text: found, citation: found });
    }
    last = start + found.length;
  }
  if (last < text.length) out.push({ text: text.slice(last) });
  return out;
}

interface CitationContextValue {
  log: EvidenceLog | null;
  open: (citation: string) => void;
}

const CitationContext = createContext<CitationContextValue | null>(null);

/** Gives the page the job's evidence log and the pop-up that shows one citation. */
export function CitationProvider({
  log,
  children,
}: {
  log: EvidenceLog | null;
  children: ReactNode;
}) {
  const [shown, setShown] = useState<string | null>(null);
  const value = useMemo(() => ({ log, open: setShown }), [log]);
  return (
    <CitationContext.Provider value={value}>
      {children}
      {shown && (
        <CitationModal
          citation={shown}
          log={log}
          onDismiss={() => setShown(null)}
        />
      )}
    </CitationContext.Provider>
  );
}

/** Open a citation from anywhere under a CitationProvider; null outside one. */
export function useOpenCitation(): ((citation: string) => void) | null {
  return useContext(CitationContext)?.open ?? null;
}

/** Text with each citation in it as a link (plain text outside a CitationProvider). */
export function CitedText({ text }: { text: string }) {
  const open = useOpenCitation();
  if (!open) return <>{text}</>;
  return (
    <>
      {splitCitations(text).map((part, i) =>
        part.citation ? (
          <Link
            key={i}
            href="#"
            onFollow={(e) => {
              e.preventDefault();
              open(part.citation!);
            }}
          >
            {part.text}
          </Link>
        ) : (
          <span key={i}>{part.text}</span>
        ),
      )}
    </>
  );
}

/** Highlighted Turtle whose citation literals open the cited query or profile. */
export function CitedTurtle({ children }: { children: string }) {
  const open = useOpenCitation();
  return (
    <TurtleHighlight onCitation={open ?? undefined}>{children}</TurtleHighlight>
  );
}

function cell(value: unknown): string {
  if (value === null || value === undefined) return "NULL";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

export function CitationModal({
  citation,
  log,
  onDismiss,
}: {
  citation: string;
  log: EvidenceLog | null;
  onDismiss: () => void;
}) {
  const { t } = useAppI18n();
  const entry = resolveCitation(citation, log);
  return (
    <Modal
      visible
      onDismiss={onDismiss}
      size="large"
      header={citation}
      footer={
        <Box float="right">
          <Button variant="primary" onClick={onDismiss}>
            {t("Close")}
          </Button>
        </Box>
      }
    >
      {!log ? (
        <Box variant="p">
          {t(
            "The query log of the job that wrote this citation is not available: the job ran before the log was kept, or its result was loaded from another job.",
          )}
        </Box>
      ) : !entry ? (
        <Box variant="p">
          {t("This citation is not in the job's query log.")}
        </Box>
      ) : entry.kind === "sql" ? (
        <SpaceBetween size="m">
          <Box variant="p">
            {t(
              "A read-only SELECT the agent ran with the sql tool. When its result reproduces a train question's expected answer, the agent writes down what the tables, columns, codes and joins in it mean, citing it.",
            )}
          </Box>
          <SpaceBetween size="xxs">
            <Box variant="h4">{t("Query")}</Box>
            <pre style={{ whiteSpace: "pre-wrap", margin: 0 }}>
              {entry.sql ?? entry.text ?? ""}
            </pre>
          </SpaceBetween>
          <Box variant="p">
            {entry.matches?.length
              ? t("Its result matches the expected answer of: {ids}.", {
                  ids: entry.matches.join(", "),
                })
              : t("Its result matches no expected answer.")}
          </Box>
          {entry.result_columns && entry.rows ? (
            <Table
              variant="embedded"
              header={
                <Box variant="h4">
                  {t("Result ({count} row(s))", {
                    count: entry.row_count ?? entry.rows.length,
                  })}
                </Box>
              }
              items={entry.rows.map((r, i) => ({ i, r }))}
              columnDefinitions={entry.result_columns.map((c, j) => ({
                id: `c${j}`,
                header: c,
                cell: (x: { r: unknown[] }) => cell(x.r[j]),
              }))}
            />
          ) : (
            <pre style={{ whiteSpace: "pre-wrap", margin: 0 }}>
              {entry.text}
            </pre>
          )}
        </SpaceBetween>
      ) : (
        <SpaceBetween size="m">
          <Box variant="p">
            {t(
              "A profile the agent ran of this table: for each column the missing values, distinct values, range and value counts.",
            )}
          </Box>
          <pre style={{ whiteSpace: "pre-wrap", margin: 0 }}>{entry.text}</pre>
        </SpaceBetween>
      )}
    </Modal>
  );
}
