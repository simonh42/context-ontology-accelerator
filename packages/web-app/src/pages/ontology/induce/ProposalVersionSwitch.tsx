// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import SegmentedControl from "@cloudscape-design/components/segmented-control";
import { useAppI18n } from "../../../i18n/LocaleProvider";

/** Which version of the proposal a pane shows while a Validate via Gold Set result is not applied. */
export type ProposalVersion = "before" | "after";

/**
 * Switches one pane between the proposal as saved ("Before") and the
 * Validate via Gold Set result ("After"), which stays read-only until applied.
 */
export function ProposalVersionSwitch({
  value,
  onChange,
}: {
  value: ProposalVersion;
  onChange: (value: ProposalVersion) => void;
}) {
  const { t } = useAppI18n();
  return (
    <SegmentedControl
      selectedId={value}
      onChange={({ detail }) => onChange(detail.selectedId as ProposalVersion)}
      label={t("Ontology version")}
      options={[
        { id: "before", text: t("Before") },
        { id: "after", text: t("After auto-modification") },
      ]}
    />
  );
}
