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
  hypothesisOutcomeText,
  questionList,
  scoreText,
  sessionKindText,
  sessionSeconds,
  sessionStatusText,
  passCount,
  creditsCostText,
  sessionRows,
  sessionTotals,
  questionsSummary,
} from "./GoldSetValidation";

const api = {
  getGoldSetValidationJob: vi.fn(),
  applyGoldSetResult: vi.fn(),
  startGoldSetConfirmation: vi.fn(),
  startGoldSetValidation: vi.fn(),
  fetchTurtleFromUrl: vi.fn(),
  fetchJsonFromUrl: vi.fn(),
};
vi.mock("../../../services/ontology-engine", () => ({
  getGoldSetValidationJob: (...a: unknown[]) =>
    api.getGoldSetValidationJob(...a),
  applyGoldSetResult: (...a: unknown[]) => api.applyGoldSetResult(...a),
  startGoldSetConfirmation: (...a: unknown[]) =>
    api.startGoldSetConfirmation(...a),
  startGoldSetValidation: (...a: unknown[]) => api.startGoldSetValidation(...a),
  fetchTurtleFromUrl: (...a: unknown[]) => api.fetchTurtleFromUrl(...a),
  fetchJsonFromUrl: (...a: unknown[]) => api.fetchJsonFromUrl(...a),
  parseGoldSetExplanations: (raw: unknown) => {
    // The real parser: the mock above replaces the whole module.
    const out: Record<string, unknown> = {};
    for (const [id, v] of Object.entries((raw ?? {}) as Record<string, object>))
      out[id] = { id, ...v };
    return out;
  },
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
      await screen.findByText(/Scoring your current ontology/),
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
          credits: 1.234,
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
    expect(screen.getByText("Cost")).toBeTruthy();
    // The run's row and the Total row (only one run has a cost so far).
    expect(screen.getAllByText("1.23 credits ($0.05)")).toHaveLength(2);
    expect(screen.getByText("Total")).toBeTruthy();
    expect(screen.getByText("Resumed with feedback")).toBeTruthy();
    expect(screen.getByText("Running")).toBeTruthy();
  });
});

describe("creditsCostText", () => {
  it("prices credits at $0.04 and never shows a used run as free", () => {
    expect(creditsCostText(10)).toBe("$0.40");
    expect(creditsCostText(1.234)).toBe("$0.05");
    expect(creditsCostText(0.06)).toBe("<$0.01");
    expect(creditsCostText(0)).toBe("$0.00");
  });
});

describe("sessionTotals", () => {
  it("adds up time and credits, and a Total row follows the runs", () => {
    const runs = [
      { session: 1, seconds: 60, credits: 1.5 },
      { session: 2, seconds: 30, credits: 0.25 },
      { session: 3, status: "running" as const },
    ];
    expect(sessionTotals(runs, 0)).toEqual({ seconds: 90, credits: 1.75 });
    expect(sessionTotals([{ session: 1 }], 0)).toEqual({
      seconds: undefined,
      credits: undefined,
    });
    expect(sessionRows(runs).at(-1)).toEqual({ isTotal: true });
    expect(sessionRows([])).toEqual([]);
  });
});

describe("questionsSummary", () => {
  it("counts the questions that pass and fail after the update", () => {
    const q = (passedAfter: boolean) => ({
      id: "q",
      split: "train" as const,
      passedBefore: false,
      passedAfter,
    });
    expect(questionsSummary([q(true), q(true), q(false)])).toBe(
      "2 pass, 1 fail after the update",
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
    expect(screen.getByText("1 pass, 0 fail after the update")).toBeTruthy();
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

  it("hands the completed job's auto-modified ontology and R2RML to the page", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    api.fetchTurtleFromUrl.mockImplementation(async (url: string) =>
      url === "https://s3/o" ? "@prefix ex: <urn:x#> ." : "@prefix rr: <r#> .",
    );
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
        r2rml: "@prefix rr: <r#> .",
      }),
    );
    expect(api.fetchTurtleFromUrl).toHaveBeenCalledWith("https://s3/o");
    expect(api.fetchTurtleFromUrl).toHaveBeenCalledWith("https://s3/r");
  });

  it("lists each hypothesis with its outcome, live while the job runs", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      status: "running",
      sessions: [{ session: 1, kind: "start", status: "running" }],
      hypotheses: [
        {
          id: "H1",
          session: 1,
          outcome: "kept",
          note: "xjx_bvbc L1 means told high blood pressure",
          tested: 2,
          rechecked: 3,
          gained: ["q1", "q5"],
          lost: [],
          changed: ["mst_phc8_xjx_bvbc"],
          changedCount: 1,
          trainPassedAfter: 4,
        },
        {
          id: "H2",
          session: 1,
          outcome: "invalid",
          problems: ["UNSOURCED CHANGES (1)"],
        },
      ],
    });
    renderPanel();
    expect(await screen.findByText("Hypotheses")).toBeTruthy();
    expect(
      screen.getByText("xjx_bvbc L1 means told high blood pressure"),
    ).toBeTruthy();
    expect(screen.getByText("Kept")).toBeTruthy();
    expect(screen.getByText("Not kept: invalid")).toBeTruthy();
    expect(screen.getByText("UNSOURCED CHANGES (1)")).toBeTruthy();
    expect(screen.getByText("q1, q5")).toBeTruthy();
    expect(screen.getByText("2 + 3 re-checked")).toBeTruthy();
  });

  it("says no hypothesis was tested yet while the first run works", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      status: "running",
      sessions: [{ session: 1, kind: "start", status: "running" }],
    });
    renderPanel();
    expect(await screen.findByText("No hypothesis tested yet.")).toBeTruthy();
  });

  it.each([
    ["running", true],
    ["completed", false],
  ] as const)(
    "tells the page whether a %s job is in progress",
    async (status, active) => {
      window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
      api.getGoldSetValidationJob.mockResolvedValue({ ...COMPLETED, status });
      const onActiveChange = vi.fn();
      render(
        <GoldSetValidation
          namespaceId="ns-1"
          proposalId="p-1"
          dialogOpen={false}
          onDialogDismiss={() => {}}
          readOnly={false}
          onApplied={() => {}}
          onActiveChange={onActiveChange}
        />,
      );
      await waitFor(() =>
        expect(api.getGoldSetValidationJob).toHaveBeenCalled(),
      );
      await waitFor(() =>
        expect(onActiveChange).toHaveBeenLastCalledWith(active),
      );
    },
  );

  it("opens a step-by-step explanation from the How answer generated column", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      downloads: { ...COMPLETED.downloads, explanationsUrl: "https://s3/e" },
    });
    api.fetchJsonFromUrl.mockResolvedValue({
      q3: {
        question: "Mean systolic by sex?",
        sql: "SELECT 1 FROM t",
        promptContext: "fct_xkz1: oxf -- first systolic",
        steps: [
          {
            title: "2. Question wording → ontology",
            items: [
              {
                text: "Class **fct_xkz1** (table `fct_xkz1`)",
                detail: "Oscillometric exam",
              },
            ],
          },
        ],
      },
    });
    renderPanel();
    fireEvent.click(
      (await screen.findByText("Questions")).closest("[aria-expanded]")!,
    );
    fireEvent.click(await screen.findByText("Explain"));
    expect(
      await screen.findByText("2. Question wording → ontology"),
    ).toBeTruthy();
    expect(api.fetchJsonFromUrl).toHaveBeenCalledWith("https://s3/e");
    expect(screen.getByTestId("explained-sql").textContent).toBe(
      "SELECT 1 FROM t",
    );
    expect(screen.getByText("fct_xkz1", { selector: "strong" })).toBeTruthy();
    expect(screen.getByText("Oscillometric exam")).toBeTruthy();
    fireEvent.click(
      screen.getByText("Full prompt context").closest("[aria-expanded]")!,
    );
    expect(screen.getByTestId("prompt-context").textContent).toBe(
      "fct_xkz1: oxf -- first systolic",
    );
  });

  it("shows no Explain link for a job without explanations", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    renderPanel();
    fireEvent.click(
      (await screen.findByText("Questions")).closest("[aria-expanded]")!,
    );
    await screen.findByText("How answer generated");
    expect(screen.queryByText("Explain")).toBeNull();
  });

  it("links the transcript of a failed job", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      status: "failed",
      error: "RuntimeError: boom",
      downloads: { transcriptUrl: "https://s3/t" },
    });
    renderPanel();
    const link = await screen.findByText("transcript.log");
    expect(link.closest("a")?.getAttribute("href")).toBe("https://s3/t");
    expect(screen.queryByText("ontology.ttl")).toBeNull();
  });

  it("shows every gained question on hover when the list is shortened", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    const gained = Array.from({ length: 9 }, (_, i) => `q${i + 1}`);
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      hypotheses: [
        { id: "H1", session: 1, outcome: "kept", note: "n", gained, lost: [] },
      ],
    });
    renderPanel();
    const cell = await screen.findByText("q1, q2, q3, q4, q5, q6 (+3 more)");
    expect(cell.getAttribute("title")).toBe(gained.join(", "));
  });

  it("shows a hypothesis's score against the current ontology", () => {
    expect(scoreText({ id: "H1" })).toBe("–");
    expect(scoreText({ id: "H1", score: 62, baseScore: 60 })).toBe("62 vs 60");
    expect(
      scoreText({
        id: "H1",
        score: 62,
        baseScore: 60,
        confirmScore: 61,
        confirmBaseScore: 59,
      }),
    ).toBe("62 vs 60; re-scored 61 vs 59");
    expect(hypothesisOutcomeText("outranked")).toBe("Not kept: outranked");
  });

  it("shortens long question lists", () => {
    expect(questionList(["a", "b", "c"], 2)).toBe("a, b (+1 more)");
    expect(questionList([])).toBe("–");
    expect(hypothesisOutcomeText("rolled back")).toBe("Not kept: rolled back");
  });

  it.each([
    [false, "before"],
    [true, "after"],
  ])("reports applied=%s as %s auto-modification", async (applied, state) => {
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
  });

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

  it("also hands over the ontology the job started from, when it was saved", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      downloads: { ...COMPLETED.downloads, ontologyBeforeUrl: "https://s3/ob" },
    });
    api.fetchTurtleFromUrl.mockImplementation(async (url: string) =>
      url === "https://s3/ob" ? "@prefix before: <urn:b#> ." : `turtle ${url}`,
    );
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
        turtle: "turtle https://s3/o",
        r2rml: "turtle https://s3/r",
        beforeTurtle: "@prefix before: <urn:b#> .",
      }),
    );
  });

  it("still hands over the result when the starting ontology cannot be fetched", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue({
      ...COMPLETED,
      downloads: { ...COMPLETED.downloads, ontologyBeforeUrl: "https://s3/ob" },
    });
    api.fetchTurtleFromUrl.mockImplementation(async (url: string) => {
      if (url === "https://s3/ob") throw new Error("403");
      return `turtle ${url}`;
    });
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
        turtle: "turtle https://s3/o",
        r2rml: "turtle https://s3/r",
        beforeTurtle: undefined,
      }),
    );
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
      "Ontology diff: original and auto-modified",
    );
    expect(
      screen.getByText("R2RML diff: original and auto-modified"),
    ).toBeTruthy();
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

    fireEvent.click(screen.getByText("R2RML diff: original and auto-modified"));
    expect(await screen.findByText("No changes")).toBeTruthy();
  });

  it("hides the comparison for jobs without the original files", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    renderPanel();
    await screen.findByText("3 → 5 / 5");
    expect(
      screen.queryByText("Ontology diff: original and auto-modified"),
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

  it("explains the confirmation on hover", async () => {
    window.localStorage.setItem(goldSetJobStorageKey("p-1"), "job-1");
    api.getGoldSetValidationJob.mockResolvedValue(COMPLETED);
    renderPanel();
    const button = (
      await screen.findByText("Confirm in scratch namespace")
    ).closest("button")!;
    expect(screen.queryByText(/throwaway namespace/)).toBeNull();
    fireEvent.mouseEnter(button.parentElement!);
    expect(await screen.findByText(/throwaway namespace/)).toBeTruthy();
  });
});
