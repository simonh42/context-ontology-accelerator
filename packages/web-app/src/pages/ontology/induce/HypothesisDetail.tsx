// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useState } from "react";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import type { GoldSetHypothesis } from "../../../services/ontology-engine";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import { CitedText } from "./citations";

/** How much of a note the table shows before "[see more]". */
export const NOTE_PREVIEW_CHARS = 160;

/**
 * The note without a leading "# Hypothesis H1" heading. The agent numbers its
 * own notes and its count can differ from the harness's id, so the id shown
 * beside the note is the only one.
 */
export function stripNoteHeading(note: string): string {
  return note.replace(/^\s*#*\s*Hypothes[ie]s?\s+H\d+\s*[:\-–]?\s*/i, "");
}

/** The start of a note, cut at a word boundary, with an ellipsis when cut. */
export function notePreview(note: string, max = NOTE_PREVIEW_CHARS): string {
  if (note.length <= max) return note;
  const cut = note.slice(0, max);
  const space = cut.lastIndexOf(" ");
  return `${(space > max / 2 ? cut.slice(0, space) : cut).trimEnd()}…`;
}

/** The kinds of source a note cites (`sql:S3, S4` counts as sql), in a fixed order. */
export function citedSourceKinds(
  note: string,
): ("sql" | "profile" | "doc" | "check")[] {
  const kinds = ["sql", "profile", "doc", "check"] as const;
  return kinds.filter((k) => new RegExp(`\\b${k}:`, "i").test(note));
}

/**
 * The Hypothesis cell: the start of the agent's note and a "[see more]" link
 * that opens the whole note with an explanation of how to read it.
 */
export function HypothesisNote({
  hypothesis,
}: {
  hypothesis: GoldSetHypothesis;
}) {
  const { t } = useAppI18n();
  const [open, setOpen] = useState(false);
  const note = stripNoteHeading(hypothesis.note ?? "");
  return (
    <>
      {note ? notePreview(note) : "–"}{" "}
      <Link
        variant="secondary"
        onFollow={(e) => {
          e.preventDefault();
          setOpen(true);
        }}
        href="#"
        ariaLabel={t("See more about hypothesis {id}", { id: hypothesis.id })}
      >
        {t("[see more]")}
      </Link>
      {open && (
        <HypothesisDetailModal
          hypothesis={hypothesis}
          onDismiss={() => setOpen(false)}
        />
      )}
    </>
  );
}

/** The whole note of one hypothesis, and what each part of it means. */
export function HypothesisDetailModal({
  hypothesis: h,
  onDismiss,
}: {
  hypothesis: GoldSetHypothesis;
  onDismiss: () => void;
}) {
  const { t } = useAppI18n();
  const kinds = citedSourceKinds(h.note ?? "");
  const sourceText: Record<(typeof kinds)[number], string> = {
    sql: t(
      "sql:S… is a SELECT the agent ran; its result reproduced the expected answer of a train question.",
    ),
    profile: t(
      "profile:… is a profile of the table or column: value counts, ranges and missing values.",
    ),
    doc: t("doc:… is a reference document that names the table or column."),
    check: t("check:… is the checker's result for a train question."),
  };
  return (
    <Modal
      visible
      onDismiss={onDismiss}
      size="large"
      header={t("Hypothesis {id}", { id: h.id })}
      footer={
        <Box float="right">
          <Button variant="primary" onClick={onDismiss}>
            {t("Close")}
          </Button>
        </Box>
      }
    >
      <SpaceBetween size="l">
        <Box variant="p">
          {t(
            "This is the agent's own note for this hypothesis: a claim about what a table, column, code or join means. Before testing a change with try, the agent describes it in hypothesis.md. The harness then answers the train questions the change should fix, and re-checks the passing questions it could break.",
          )}
        </Box>

        <SpaceBetween size="xs">
          <Box variant="h4">{t("The note")}</Box>
          <Box variant="p">
            <span style={{ whiteSpace: "pre-wrap" }}>
              {h.note ? (
                <CitedText text={stripNoteHeading(h.note)} />
              ) : (
                t("The agent wrote no note for this hypothesis.")
              )}
            </span>
          </Box>
        </SpaceBetween>

        <SpaceBetween size="xs">
          <Box variant="h4">{t("Where the meaning comes from")}</Box>
          <Box variant="p">
            {t(
              "The warehouse names say nothing, so meaning can only come from the job's own material: the data, the train questions and their expected answers, and any reference documents. Every changed description must cite a source, or the harness rejects the hypothesis.",
            )}
          </Box>
          {kinds.length ? (
            <ul>
              {kinds.map((k) => (
                <li key={k}>{sourceText[k]}</li>
              ))}
            </ul>
          ) : (
            <Box variant="p" color="text-body-secondary">
              {t(
                "The note names no source; the citations are in the ontology itself.",
              )}
            </Box>
          )}
        </SpaceBetween>

        {!!h.changed?.length && (
          <SpaceBetween size="xs">
            <Box variant="h4">{t("What it changed")}</Box>
            <Box variant="p">
              {h.changed.join(", ")}
              {(h.changedCount ?? 0) > h.changed.length
                ? t(" and {count} more", {
                    count: (h.changedCount ?? 0) - h.changed.length,
                  })
                : ""}
            </Box>
          </SpaceBetween>
        )}

        <SpaceBetween size="xs">
          <Box variant="h4">{t("Was it accepted?")}</Box>
          <Box variant="p">
            {h.outcome === "kept"
              ? t(
                  "Kept: the best hypothesis of its wave, and it answered more train questions than the ontology without it, again when the two were re-scored. It is part of the result.",
                )
              : h.outcome === "outranked"
                ? t(
                    "Not kept: another hypothesis in the same wave scored higher. The agent may propose it again in a later wave.",
                  )
                : h.outcome === "rolled back"
                  ? t(
                      "Not kept: the best of its wave, but it did not answer more train questions than the ontology without it, or the gain did not hold up when the two were re-scored.",
                    )
                  : h.outcome === "invalid"
                    ? t(
                        "Not kept: it failed a check (listed below). The agent may fix it and propose it again; that shows as a new hypothesis.",
                      )
                    : t("Not decided yet.")}
          </Box>
          {h.score !== undefined ? (
            <Box variant="p">
              {t(
                "Wave {wave}: it answered {score} of the train questions; the ontology without it answered {base}.",
                {
                  wave: h.wave ?? "–",
                  score: h.score,
                  base: h.baseScore ?? "–",
                },
              )}
              {h.confirmScore !== undefined
                ? " " +
                  t("Re-scored: {score} against {base}.", {
                    score: h.confirmScore,
                    base: h.confirmBaseScore ?? "–",
                  })
                : ""}
            </Box>
          ) : null}
          {h.gained?.length || h.lost?.length ? (
            <Box variant="p">
              {t("Gained: {gained}. Lost: {lost}.", {
                gained: h.gained?.length ? h.gained.join(", ") : t("none"),
                lost: h.lost?.length ? h.lost.join(", ") : t("none"),
              })}
            </Box>
          ) : null}
          {!!h.problems?.length && (
            <ul>
              {h.problems.map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
          )}
        </SpaceBetween>

        <Box variant="small" color="text-body-secondary">
          {t(
            "The note says what the agent believed; only the outcome says whether the harness accepted it.",
          )}
        </Box>
      </SpaceBetween>
    </Modal>
  );
}
