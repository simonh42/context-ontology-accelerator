// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ReactNode } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Modal from "@cloudscape-design/components/modal";
import Spinner from "@cloudscape-design/components/spinner";
import SpaceBetween from "@cloudscape-design/components/space-between";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import type { GoldSetExplanation } from "../../../services/ontology-engine";

/** Render `**bold**` and `` `code` `` in an explanation line. */
export function inlineMarkup(text: string): ReactNode[] {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part, i) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4)
      return <strong key={i}>{part.slice(2, -2)}</strong>;
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2)
      return <code key={i}>{part.slice(1, -1)}</code>;
    return part;
  });
}

/**
 * The pop-up behind a question's "How answer generated" link: the SQL, then each
 * step from the question's wording to the ontology, the R2RML, the joins and the
 * codes in its conditions. The steps are built from the ontology and the parsed
 * SQL (no model), so they show what the ontology says, not a guess.
 */
export function HowGenerated({
  questionId,
  explanation,
  loading,
  error,
  onDismiss,
}: {
  questionId: string;
  explanation: GoldSetExplanation | undefined;
  loading: boolean;
  error: string | null;
  onDismiss: () => void;
}) {
  const { t } = useAppI18n();
  return (
    <Modal
      visible
      size="large"
      onDismiss={onDismiss}
      header={t("How the answer to {id} was generated", { id: questionId })}
    >
      <SpaceBetween size="m">
        {loading && <Spinner />}
        {error && <Alert type="error">{error}</Alert>}
        {!loading && !error && !explanation && (
          <Alert type="info">
            {t("No explanation is available for this question.")}
          </Alert>
        )}
        {explanation && (
          <>
            {explanation.question && (
              <Box variant="p">
                <strong>{t("Question")}:</strong> {explanation.question}
              </Box>
            )}
            {explanation.sql && (
              <pre
                data-testid="explained-sql"
                style={{
                  whiteSpace: "pre-wrap",
                  margin: 0,
                  padding: 8,
                  background:
                    "var(--color-background-code-editor-default, #f4f4f4)",
                }}
              >
                {explanation.sql}
              </pre>
            )}
            {explanation.steps.map((step) => (
              <div key={step.title}>
                <Box variant="h4">{step.title}</Box>
                <ul style={{ marginTop: 4 }}>
                  {step.items.map((item, i) => (
                    <li key={i}>
                      {inlineMarkup(item.text)}
                      {item.detail && (
                        <Box variant="small" color="text-body-secondary">
                          {item.detail}
                        </Box>
                      )}
                    </li>
                  ))}
                </ul>
              </div>
            ))}
            {explanation.promptContext && (
              <ExpandableSection
                headerText={t("Full prompt context")}
                headerDescription={t(
                  "The schema text the SQL writer received for this question, exactly as sent.",
                )}
              >
                <pre
                  data-testid="prompt-context"
                  style={{
                    whiteSpace: "pre-wrap",
                    margin: 0,
                    maxHeight: 360,
                    overflow: "auto",
                  }}
                >
                  {explanation.promptContext}
                </pre>
              </ExpandableSection>
            )}
          </>
        )}
      </SpaceBetween>
    </Modal>
  );
}
