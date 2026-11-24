// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ProposalVersionSwitch } from "./ProposalVersionSwitch";

describe("ProposalVersionSwitch", () => {
  it("offers before and after and reports the choice", () => {
    const onChange = vi.fn();
    render(<ProposalVersionSwitch value="before" onChange={onChange} />);
    // Cloudscape gives each segment a data-testid equal to its id (the text is
    // repeated by the narrow-viewport Select).
    expect(screen.getByTestId("before")).toBeTruthy();
    fireEvent.click(screen.getByTestId("after"));
    expect(onChange).toHaveBeenCalledWith("after");
  });
});
