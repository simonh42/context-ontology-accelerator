// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { GoldSetJob } from "../../../services/ontology-engine";
import {
  GoldSetValidation,
  goldSetJobIsActive,
  expectedText,
  formatDuration,
  goldSetJobStorageKey,
  holdoutPercentOf,
  sessionKindText,
  sessionSeconds,
  sessionStatusText,
  passCount,
  questionsSummary,
} from "./GoldSetValidation";

const api = {
  getGoldSetValidationJob: vi.fn(),
  applyGoldSetResult: vi.fn(),
  startGoldSetConfirmation: vi.fn(),
  startGoldSetValidation: vi.fn(),
  fetchTurtleFromUrl: vi.fn(),
};
vi.mock("../../../services/ontology-engine", () => ({
  getGoldSetValidationJob: (...a: unknown[]) =>
    api.getGoldSetValidationJob(...a),
  applyGoldSetResult: (...a: unknown[]) => api.applyGoldSetResult(...a),
  startGoldSetConfirmation: (...a: unknown[]) =>
    api.startGoldSetConfirmation(...a),
  startGoldSetValidation: (...a: unknown[]) => api.startGoldSetValidation(...a),
  fetchTurtleFromUrl: (...a: unknown[]) => api.fetchTurtleFromUrl(...a),
}));
vi.mock("@components/ApiClientProvider", () => ({ useApiClient: () => ({}) }));

const COMPLETED: GoldSetJob = {
  jobId: "job-1",
  proposalId: "p-1",
  status: "completed",
  createdAt: "2026-11-20T00:00:00Z",
  goldSetName: "nhanes-bp",
  trainCount: 5,
  holdoutCount: 2,
  trainPassedBefore: 3,
  trainPassedAfter: 5,
  holdoutPassedBefore: 0,
  holdoutPassedAfter: 1,
  triplesAdded: 12,
  triplesRemoved: 2,
  questions: [
    {
      id: "q3",
      split: "train",
      question: "Mean systolic by sex?",
      passedBefore: false,
      passedAfter: true,
      expectedAnswer: "female, 121.8; male, 126.7",
      generated: "female, 121.80; male, 126.70",
    },
  ],
  downloads: {
    ontologyUrl: "https://s3/o",
    r2rmlUrl: "https://s3/r",
    diffUrl: "https://s3/d",
    reportUrl: "https://s3/m",
  },
};

function renderPanel(readOnly = false, onApplied = () => {}) {
  return render(
    <GoldSetValidation
      namespaceId="ns-1"
      proposalId="p-1"
      dialogOpen={false}
      onDialogDismiss={() => {}}
      readOnly={readOnly}
      onApplied={onApplied}
    />,
  );
}

afterEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
});

describe("goldSetJobIsActive", () => {
  it("polls a running job and a running confirmation only", () => {
    expect(goldSetJobIsActive(null)).toBe(false);
    expect(goldSetJobIsActive({ ...COMPLETED, status: "running" })).toBe(true);
    expect(goldSetJobIsActive(COMPLETED)).toBe(false);
    expect(
      goldSetJobIsActive({
        ...COMPLETED,
        confirmation: { status: "running" },
      }),
    ).toBe(true);
    expect(
      goldSetJobIsActive({
        ...COMPLETED,
        confirmation: { status: "failed" },
      }),
    ).toBe(false);
  });
});

describe("holdoutPercentOf", () => {
  it("keeps the file's split by default and sends a chosen percentage", () => {
    expect(holdoutPercentOf("file")).toBeUndefined();
    expect(holdoutPercentOf("30")).toBe(30);
    expect(holdoutPercentOf("0")).toBe(0);
  });
});

describe("expectedText", () => {
  const base = {
    id: "q",
    split: "train" as const,
    passedBefore: false,
    passedAfter: false,
  };
  it("shows the answer, its tolerance, or that it should be declined", () => {
    expect(
      expectedText({ ...base, match: "number", expectedAnswer: "2137" }),
    ).toBe("2137");
    expect(
      expectedText({
        ...base,
        match: "rows",
        expectedAnswer: "female, 121.8; male, 126.7",
        tolerance: 0.1,
      }),
    ).toBe("female, 121.8; male, 126.7 (± 0.1)");
    expect(expectedText({ ...base, match: "refusal" })).toBe(
      "Should be declined",
    );
    expect(expectedText(base)).toBe("");
  });
});

describe("kiro-cli run rows", () => {
  it("counts a running run's time live and a finished run's time as final", () => {
    const now = Date.parse("2026-11-23T18:35:30Z");
    expect(
      sessionSeconds(
        { status: "running", startedAt: "2026-11-23T18:32:00Z" },
        now,
      ),
    ).toBe(210);
    expect(sessionSeconds({ status: "done", seconds: 61 }, now)).toBe(61);
    expect(sessionSeconds({ status: "checking" }, now)).toBeUndefined();
  });

  it("formats durations and names statuses and run kinds", () => {
    expect(formatDuration(42)).toBe("42s");
    expect(formatDuration(185)).toBe("3m 05s");
    expect(formatDuration(3720)).toBe("1h 02m");
    expect(formatDuration(undefined)).toBe("–");
    expect(sessionStatusText("timed_out")).toBe("Timed out");
    expect(sessionKindText("nudge")).toBe("Resumed after going silent");
    expect(sessionKindText(undefined)).toBe("–");
  });

  it("says kiro-cli has not started while the input is still being checked", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      status: "running",
      questions: [],
      downloads: undefined,
      sessions: [],
    });
    renderPanel();
    expect(
      await screen.findByText(/kiro-cli has not started yet/),
    ).toBeTruthy();
  });

  it("lists a row per run, the running one included", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      status: "running",
      questions: [],
      downloads: undefined,
      sessions: [
        {
          session: 1,
          kind: "start",
          status: "done",
          seconds: 61,
          summary: "80/90 questions pass",
          trainPassed: 80,
          holdoutPassed: 8,
        },
        {
          session: 2,
          kind: "feedback",
          status: "running",
          startedAt: new Date().toISOString(),
        },
      ],
    });
    renderPanel();
    expect(await screen.findByText("kiro-cli runs")).toBeTruthy();
    expect(screen.getByText("80/90 questions pass")).toBeTruthy();
    expect(screen.getByText("Resumed with feedback")).toBeTruthy();
    expect(screen.getByText("Running")).toBeTruthy();
  });
});

describe("questionsSummary", () => {
  it("counts the questions that pass and fail after the fix", () => {
    const q = (passedAfter: boolean) => ({
      id: "q",
      split: "train" as const,
      passedBefore: false,
      passedAfter,
    });
    expect(questionsSummary([q(true), q(true), q(false)])).toBe(
      "2 pass, 1 fail after the fix",
    );
  });
});

describe("passCount", () => {
  it("shows before, after and total, with a dash for a phase not reached", () => {
    expect(passCount(3, 5, 5)).toBe("3 → 5 / 5");
    expect(passCount(3, undefined, 5)).toBe("3 → – / 5");
  });
});

describe("GoldSetValidation", () => {
  it("says how the holdout was chosen", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      holdoutPercent: 30,
    });
    renderPanel();
    expect(
      await screen.findByText("nhanes-bp · random 30% holdout"),
    ).toBeTruthy();
  });

  it("says when a job ran with no holdout", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      holdoutPercent: 0,
      holdoutCount: 0,
    });
    renderPanel();
    expect(await screen.findByText("nhanes-bp · no holdout")).toBeTruthy();
  });

  it("offers the file's split and random percentages in the dialog", () => {
    render(
      <GoldSetValidation
        namespaceId="ns-1"
        proposalId="p-1"
        dialogOpen
        onDialogDismiss={() => {}}
        readOnly={false}
        onApplied={() => {}}
      />,
    );
    expect(screen.getByText("Holdout questions")).toBeTruthy();
    expect(screen.getByText("As marked in the file")).toBeTruthy();
  });

  it("shows nothing without a job", () => {
    renderPanel();
    expect(screen.queryByText("Apply auto-modified ontology")).toBeNull();
  });

  it("reloads the remembered job and shows its result", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    renderPanel();
    expect(await screen.findByText("3 → 5 / 5")).toBeTruthy();
    // The questions are collapsed under a header that says how they fared.
    expect(screen.getByText("1 pass, 0 fail after the fix")).toBeTruthy();
    const toggle = screen.getByText("Questions").closest("[aria-expanded]");
    expect(toggle?.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(toggle!);
    await waitFor(() =>
      expect(toggle?.getAttribute("aria-expanded")).toBe("true"),
    );
    expect(screen.getByText("Mean systolic by sex?")).toBeTruthy();
    expect(screen.getByText("female, 121.80; male, 126.70")).toBeTruthy();
    expect(screen.getByText("+12 / −2")).toBeTruthy();
    expect(api.getGoldSetValidationJob.mock.calls[0].slice(1)).toEqual([
      "ns-1",
      "p-1",
      "job-1",
    ]);
  });

  it("hands the completed job's auto-modified ontology to the page", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    api.fetchTurtleFromUrl.mockResolvedValue("@prefix ex: <urn:x#> .");
    const received = vi.fn();
    render(
      <GoldSetValidation
        namespaceId="ns-1"
        proposalId="p-1"
        dialogOpen={false}
        onDialogDismiss={() => {}}
        readOnly={false}
        onApplied={() => {}}
        onAutoModifiedOntology={received}
      />,
    );
    await waitFor(() =>
      expect(received).toHaveBeenCalledWith({
        turtle: "@prefix ex: <urn:x#> .",
      }),
    );
    expect(api.fetchTurtleFromUrl).toHaveBeenCalledWith("https://s3/o");
  });

  it.each([
    [false, "before"],
    [true, "after"],
  ])(
    "reports applied=%s as %s auto-modification",
    async (applied, state) => {
      window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
      api.getGoldSetValidationJob.mockResolvedValue({ ...COMPLETED, applied });
      api.fetchTurtleFromUrl.mockResolvedValue("");
      const received = vi.fn();
      render(
        <GoldSetValidation
          namespaceId="ns-1"
          proposalId="p-1"
          dialogOpen={false}
          onDialogDismiss={() => {}}
          readOnly={false}
          onApplied={() => {}}
          onAutoModificationState={received}
        />,
      );
      await waitFor(() => expect(received).toHaveBeenLastCalledWith(state));
    },
  );

  it("has no before/after while no job has a result", () => {
    const received = vi.fn();
    render(
      <GoldSetValidation
        namespaceId="ns-1"
        proposalId="p-1"
        dialogOpen={false}
        onDialogDismiss={() => {}}
        readOnly={false}
        onApplied={() => {}}
        onAutoModificationState={received}
      />,
    );
    expect(received).toHaveBeenLastCalledWith(null);
  });

  it("reports an auto-modified ontology that cannot be fetched", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    api.fetchTurtleFromUrl.mockRejectedValue(new Error("403"));
    const received = vi.fn();
    render(
      <GoldSetValidation
        namespaceId="ns-1"
        proposalId="p-1"
        dialogOpen={false}
        onDialogDismiss={() => {}}
        readOnly={false}
        onApplied={() => {}}
        onAutoModifiedOntology={received}
      />,
    );
    await waitFor(() =>
      expect(received).toHaveBeenCalledWith({ error: "403" }),
    );
  });

  it("applies the result and refreshes the proposal", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    api.applyGoldSetResult.mockResolvedValue({ status: "updated" });
    const onApplied = vi.fn();
    renderPanel(false, onApplied);
    fireEvent.click(
      (await screen.findByText("Apply auto-modified ontology")).closest(
        "button",
      )!,
    );
    await waitFor(() => expect(onApplied).toHaveBeenCalled());
    expect(api.applyGoldSetResult.mock.calls[0].slice(1)).toEqual([
      "ns-1",
      "p-1",
      "job-1",
    ]);
  });

  it("cannot apply to a read-only proposal or twice", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    renderPanel(true);
    expect(
      (await screen.findByText("Apply auto-modified ontology")).closest(
        "button",
      ),
    ).toBeDisabled();
  });

  it("shows each output file side by side with its original once opened", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      downloads: {
        ...COMPLETED.downloads!,
        ontologyBeforeUrl: "https://s3/ob",
        r2rmlBeforeUrl: "https://s3/rb",
      },
    });
    const files: Record<string, string> = {
      "https://s3/ob": ":A a owl:Class .\n:B a owl:Class .",
      "https://s3/o":
        ':A a owl:Class .\n:B a owl:Class ;\n  rdfs:comment "systolic, mm Hg" .',
      "https://s3/rb": '<#TM> rr:tableName "p_bpxo" .',
      "https://s3/r": '<#TM> rr:tableName "p_bpxo" .',
    };
    api.fetchTurtleFromUrl.mockImplementation(
      async (url: string) => files[url],
    );
    renderPanel();
    const ontology = await screen.findByText(
      "Ontology: original and auto-modified",
    );
    expect(screen.getByText("R2RML: original and auto-modified")).toBeTruthy();
    expect(api.fetchTurtleFromUrl).not.toHaveBeenCalled();

    fireEvent.click(ontology);
    expect(
      await screen.findByText(/rdfs:comment "systolic, mm Hg" \./),
    ).toBeTruthy();
    expect(screen.getByText(/:B a owl:Class \.$/)).toBeTruthy(); // removed line, left side
    expect(api.fetchTurtleFromUrl.mock.calls.map((c) => c[0]).sort()).toEqual([
      "https://s3/o",
      "https://s3/ob",
    ]);

    fireEvent.click(screen.getByText("R2RML: original and auto-modified"));
    expect(await screen.findByText("No changes")).toBeTruthy();
  });

  it("hides the comparison for jobs without the original files", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    renderPanel();
    await screen.findByText("3 → 5 / 5");
    expect(
      screen.queryByText("Ontology: original and auto-modified"),
    ).toBeNull();
  });

  it("starts a confirmation", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    api.startGoldSetConfirmation.mockResolvedValue({});
    renderPanel();
    fireEvent.click(
      (await screen.findByText("Confirm in scratch namespace")).closest(
        "button",
      )!,
    );
    await waitFor(() =>
      expect(api.startGoldSetConfirmation).toHaveBeenCalledTimes(1),
    );
  });
});
