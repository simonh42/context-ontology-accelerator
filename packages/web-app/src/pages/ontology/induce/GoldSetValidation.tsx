// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useCallback, useEffect, useRef, useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import FileUpload from "@cloudscape-design/components/file-upload";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import Modal from "@cloudscape-design/components/modal";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import { useApiClient } from "@components/ApiClientProvider";
import { SideBySideDiff } from "@components/SideBySideDiff";
import { ButtonWithHint } from "@components/ButtonWithHint";
import { HypothesisNote } from "./HypothesisDetail";
import { type EvidenceLog, parseEvidence } from "./citations";
import { HowGenerated } from "./HowGenerated";
import {
  applyGoldSetResult,
  fetchJsonFromUrl,
  fetchTurtleFromUrl,
  getGoldSetValidationJob,
  parseGoldSetExplanations,
  startGoldSetConfirmation,
  startGoldSetValidation,
  type GoldSetExplanation,
  type GoldSetHypothesis,
  type GoldSetHypothesisOutcome,
  type GoldSetJob,
  type GoldSetJobStatus,
  type GoldSetQuestionResult,
  type GoldSetSession,
  type GoldSetSessionStatus,
} from "../../../services/ontology-engine";
import { useAppI18n, type AppTranslate } from "../../../i18n/LocaleProvider";
import { formatEnglishMessage } from "../../../i18n/appMessages";

const POLL_MS = 5000;
const TERMINAL: GoldSetJobStatus[] = ["completed", "failed"];

/** Remembers the last job per proposal, so a reload keeps showing (and polling) it. */
export const goldSetJobStorageKey = (proposalId: string) =>
  `coa.goldSetJob.${proposalId}`;

const HOLDOUT_FROM_FILE = "file";
// 0 trains on every question: nothing measures whether the update generalizes.
export const HOLDOUT_PERCENTS = [0, 10, 20, 30, 40, 50];

/** The API's `holdoutPercent` for a holdout choice; undefined keeps the file's split. */
export function holdoutPercentOf(choice: string): number | undefined {
  return choice === HOLDOUT_FROM_FILE ? undefined : Number(choice);
}

export const SESSION_STATUS_TYPE: Record<
  GoldSetSessionStatus,
  "loading" | "in-progress" | "success" | "warning" | "error" | "stopped"
> = {
  running: "loading",
  checking: "in-progress",
  done: "success",
  stalled: "warning",
  timed_out: "warning",
  failed: "error",
  stopped: "stopped",
};

export function sessionStatusText(
  status: GoldSetSessionStatus,
  t: AppTranslate = formatEnglishMessage,
): string {
  switch (status) {
    case "running":
      return t("Running");
    case "checking":
      return t("Checking its changes");
    case "done":
      return t("Done");
    case "stalled":
      return t("Went silent");
    case "timed_out":
      return t("Timed out");
    case "failed":
      return t("Failed");
    case "stopped":
      return t("Stopped");
  }
}

export function sessionKindText(
  kind: string | undefined,
  t: AppTranslate = formatEnglishMessage,
): string {
  if (kind === "feedback") return t("Resumed with feedback");
  if (kind === "nudge") return t("Resumed after going silent");
  if (kind === "start") return t("First run");
  return "–";
}

/** What one Kiro credit costs when bought as an add-on (the published price). */
export const USD_PER_CREDIT = 0.04;

/** The dollar cost of some credits, "$0.05"; "<$0.01" when it rounds to nothing. */
export function creditsCostText(credits: number): string {
  const usd = credits * USD_PER_CREDIT;
  return usd > 0 && usd < 0.005 ? "<$0.01" : `$${usd.toFixed(2)}`;
}

/** A run's duration: final once it ended, live (from `startedAt`) while kiro-cli runs. */
export function sessionSeconds(
  s: GoldSetSession,
  now: number,
): number | undefined {
  if (s.seconds !== undefined) return s.seconds;
  if (s.status !== "running" || !s.startedAt) return undefined;
  return Math.max(0, Math.round((now - Date.parse(s.startedAt)) / 1000));
}

/** A row of the kiro-cli runs table: a run, or the "Total" row after the last one. */
export type SessionRow = GoldSetSession & { isTotal?: boolean };

/** The time and credits of all runs so far (a running run counts for its time so far). */
export function sessionTotals(
  sessions: GoldSetSession[],
  now: number,
): { seconds: number | undefined; credits: number | undefined } {
  const seconds = sessions
    .map((s) => sessionSeconds(s, now))
    .filter((v): v is number => v !== undefined);
  const credits = sessions
    .map((s) => s.credits)
    .filter((v): v is number => v != null);
  return {
    seconds: seconds.length ? seconds.reduce((a, b) => a + b, 0) : undefined,
    credits: credits.length ? credits.reduce((a, b) => a + b, 0) : undefined,
  };
}

/** The runs followed by a "Total" row (none when there are no runs). */
export function sessionRows(sessions: GoldSetSession[]): SessionRow[] {
  return sessions.length ? [...sessions, { isTotal: true }] : [];
}

/** "42s", "3m 05s", "1h 02m". */
export function formatDuration(seconds: number | undefined): string {
  if (seconds === undefined) return "–";
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  if (h) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m) return `${m}m ${String(s).padStart(2, "0")}s`;
  return `${s}s`;
}

/** The expected answer as shown: the value with its tolerance, or that it should be declined. */
export function expectedText(
  q: GoldSetQuestionResult,
  t: AppTranslate = formatEnglishMessage,
): string {
  if (q.match === "refusal") return t("Should be declined");
  if (q.expectedAnswer === undefined) return "";
  return q.tolerance
    ? t("{answer} (± {tolerance})", {
        answer: q.expectedAnswer,
        tolerance: q.tolerance,
      })
    : q.expectedAnswer;
}

/** Whether the page should keep polling this job. */
export function goldSetJobIsActive(job: GoldSetJob | null): boolean {
  if (!job) return false;
  if (!TERMINAL.includes(job.status)) return true;
  const conf = job.confirmation;
  return !!conf && !TERMINAL.includes(conf.status);
}

/** "3 → 5 / 5": passed before, after, of total; a dash for a phase not reached. */
/** The collapsed Questions header's summary: how many pass after, and how many fail. */
export function questionsSummary(
  questions: GoldSetQuestionResult[],
  t: AppTranslate = formatEnglishMessage,
): string {
  const passed = questions.filter((q) => q.passedAfter).length;
  return t("{passed} pass, {failed} fail after the update", {
    passed,
    failed: questions.length - passed,
  });
}

export function passCount(
  before: number | undefined,
  after: number | undefined,
  total: number | undefined,
): string {
  const b = before ?? "–";
  const a = after ?? "–";
  return `${b} → ${a} / ${total ?? "–"}`;
}

function statusType(
  s: GoldSetJobStatus,
): "pending" | "loading" | "success" | "error" {
  return s === "pending"
    ? "pending"
    : s === "running"
      ? "loading"
      : s === "completed"
        ? "success"
        : "error";
}

/**
 * Validate via Gold Set: the start dialog plus the job's progress and result
 * (before/after per question, Apply, Confirm in scratch namespace, downloads).
 */
/** One output file, original beside auto-modified; both are fetched the first time it is opened. */
function GoldSetFileDiff({
  title,
  beforeUrl,
  afterUrl,
}: {
  title: string;
  beforeUrl: string;
  afterUrl: string;
}) {
  const { t } = useAppI18n();
  const [expanded, setExpanded] = useState(false);
  const [texts, setTexts] = useState<{ before: string; after: string } | null>(
    null,
  );
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!expanded || texts) return;
    let cancelled = false;
    Promise.all([fetchTurtleFromUrl(beforeUrl), fetchTurtleFromUrl(afterUrl)])
      .then(([before, after]) => {
        if (!cancelled) setTexts({ before, after });
      })
      .catch((e: Error) => {
        if (!cancelled) setError(e.message);
      });
    return () => {
      cancelled = true;
    };
  }, [expanded, texts, beforeUrl, afterUrl]);

  return (
    <ExpandableSection
      headerText={title}
      expanded={expanded}
      onChange={({ detail }) => setExpanded(detail.expanded)}
    >
      {error ? (
        <Alert type="error">{error}</Alert>
      ) : texts ? (
        <SideBySideDiff
          before={texts.before}
          after={texts.after}
          beforeLabel={t("Original")}
          afterLabel={t("Auto-modified")}
        />
      ) : (
        <StatusIndicator type="loading">{t("Loading")}</StatusIndicator>
      )}
    </ExpandableSection>
  );
}

/** The auto-modified files of a completed job, as the proposal page shows them. */
export interface AutoModifiedFiles {
  turtle: string;
  r2rml?: string;
  /** The ontology the job started from; absent for jobs that predate saving it. */
  beforeTurtle?: string;
}

const HYPOTHESIS_OUTCOME_TYPE: Record<
  GoldSetHypothesisOutcome,
  "success" | "stopped" | "error"
> = {
  kept: "success",
  outranked: "stopped",
  "rolled back": "stopped",
  invalid: "error",
};

/** "62 vs 60" (and the confirming re-score for the best of a wave), or a dash. */
export function scoreText(
  h: GoldSetHypothesis,
  t: AppTranslate = formatEnglishMessage,
): string {
  if (h.score === undefined) return "–";
  const first = t("{score} vs {base}", {
    score: h.score,
    base: h.baseScore ?? "–",
  });
  return h.confirmScore === undefined
    ? first
    : t("{first}; re-scored {score} vs {base}", {
        first,
        score: h.confirmScore,
        base: h.confirmBaseScore ?? "–",
      });
}

export function hypothesisOutcomeText(
  outcome: GoldSetHypothesisOutcome | undefined,
  t: AppTranslate = formatEnglishMessage,
): string {
  if (outcome === "kept") return t("Kept");
  // These all mean the change is not part of the result.
  if (outcome === "outranked") return t("Not kept: outranked");
  if (outcome === "rolled back") return t("Not kept: rolled back");
  if (outcome === "invalid") return t("Not kept: invalid");
  return "";
}

/** `q1, q2 (+3 more)`: a question list short enough for a table cell. */
export function questionList(
  ids: string[] | undefined,
  max = 6,
  t: AppTranslate = formatEnglishMessage,
): string {
  if (!ids?.length) return "–";
  const shown = ids.slice(0, max).join(", ");
  return ids.length > max
    ? t("{items} (+{count} more)", { items: shown, count: ids.length - max })
    : shown;
}

/** A shortened question list whose hover shows every question when some are hidden. */
function QuestionListCell({ ids }: { ids: string[] | undefined }) {
  const { t } = useAppI18n();
  const text = questionList(ids, 6, t);
  return ids && ids.length > 6 ? (
    <span title={ids.join(", ")}>{text}</span>
  ) : (
    <>{text}</>
  );
}

/**
 * The hypotheses the agent tested with `try`, newest last: what it believed,
 * whether the harness kept it, and which questions it won or lost. Refreshed with
 * the job while it runs.
 */
export function GoldSetHypotheses({
  hypotheses,
}: {
  hypotheses: GoldSetHypothesis[];
}) {
  const { t } = useAppI18n();
  const kept = hypotheses.filter((h) => h.outcome === "kept").length;
  const [open, setOpen] = useState(true);
  return (
    <ExpandableSection
      headerText={t("Hypotheses")}
      headerCounter={hypotheses.length ? `(${hypotheses.length})` : undefined}
      headerDescription={
        hypotheses.length
          ? t(
              "{kept} kept; only kept hypotheses are in the result. In each wave the agent proposes several hypotheses, each a change to the same ontology, and every one is scored on all train questions. Only the best is kept, and only if it answers more train questions than the ontology without it, again when the two are re-scored. Outranked: another hypothesis in the wave scored higher. Rolled back: the best of its wave, but no confirmed gain. Invalid: it failed a check (a leak, a missing citation or a validation error).",
              {
                kept,
              },
            )
          : undefined
      }
      expanded={open}
      onChange={({ detail }) => setOpen(detail.expanded)}
    >
      <Table
        variant="embedded"
        items={hypotheses}
        wrapLines
        // Drag a column edge to widen it; long notes and problem lists wrap.
        resizableColumns
        empty={
          <Box textAlign="center" color="text-body-secondary">
            {t("No hypothesis tested yet.")}
          </Box>
        }
        columnDefinitions={[
          {
            id: "id",
            width: 70,
            minWidth: 60,
            header: "ID",
            cell: (h) => h.id,
          },
          {
            id: "run",
            width: 70,
            minWidth: 60,
            header: t("Run"),
            cell: (h) => h.session ?? "–",
          },
          {
            id: "wave",
            width: 70,
            minWidth: 60,
            header: t("Wave"),
            cell: (h) => h.wave ?? "–",
          },
          {
            id: "score",
            width: 150,
            minWidth: 60,
            header: t("Score vs current"),
            cell: (h) => scoreText(h, t),
          },
          {
            id: "outcome",
            width: 180,
            minWidth: 60,
            header: t("Outcome"),
            cell: (h) =>
              h.outcome ? (
                <SpaceBetween size="xxs">
                  <StatusIndicator type={HYPOTHESIS_OUTCOME_TYPE[h.outcome]}>
                    {hypothesisOutcomeText(h.outcome, t)}
                  </StatusIndicator>
                  {h.problems?.map((p) => (
                    <Box key={p} variant="small" color="text-status-error">
                      {p}
                    </Box>
                  ))}
                </SpaceBetween>
              ) : (
                "–"
              ),
          },
          {
            id: "hypothesis",
            width: 420,
            minWidth: 60,
            header: t("Hypothesis"),
            cell: (h) => <HypothesisNote hypothesis={h} />,
          },
          {
            id: "changed",
            width: 220,
            minWidth: 60,
            header: t("Ontology changes"),
            cell: (h) =>
              h.changed?.length
                ? `${h.changed.join(", ")}${
                    (h.changedCount ?? 0) > h.changed.length
                      ? ` (+${(h.changedCount ?? 0) - h.changed.length})`
                      : ""
                  }`
                : "–",
          },
          {
            id: "tested",
            width: 130,
            minWidth: 60,
            header: t("Tested"),
            cell: (h) =>
              t("{tested} + {rechecked} re-checked", {
                tested: h.tested ?? 0,
                rechecked: h.rechecked ?? 0,
              }),
          },
          {
            id: "gained",
            width: 150,
            minWidth: 60,
            header: t("Gained"),
            cell: (h) => <QuestionListCell ids={h.gained} />,
          },
          {
            id: "lost",
            width: 120,
            minWidth: 60,
            header: t("Lost"),
            cell: (h) => <QuestionListCell ids={h.lost} />,
          },
          {
            id: "passing",
            width: 110,
            minWidth: 60,
            header: t("Train passed"),
            cell: (h) => h.trainPassedAfter ?? "–",
          },
          {
            id: "at",
            width: 110,
            minWidth: 60,
            header: t("Decided"),
            cell: (h) => (h.at ? new Date(h.at).toLocaleTimeString() : "–"),
          },
        ]}
      />
    </ExpandableSection>
  );
}

export function GoldSetValidation({
  namespaceId,
  proposalId,
  dialogOpen,
  onDialogDismiss,
  readOnly,
  onApplied,
  onAutoModifiedOntology,
  onAutoModificationState,
  onEvidence,
  onActiveChange,
}: {
  namespaceId: string;
  proposalId: string;
  dialogOpen: boolean;
  onDialogDismiss: () => void;
  readOnly: boolean;
  onApplied: () => void;
  /**
   * Receives the completed job's auto-modified ontology and R2RML Turtle (fetched
   * once per job), an error message if they could not be fetched, or null when
   * there is none.
   */
  onAutoModifiedOntology?: (
    result: AutoModifiedFiles | { error: string } | null,
  ) => void;
  /**
   * ``before`` while the latest completed job's result is not applied, ``after``
   * once it is, null when no job with a result has finished.
   */
  onAutoModificationState?: (state: "before" | "after" | null) => void;
  /**
   * Receives the completed job's query and profile log (what its evidence
   * citations point to), fetched once per job; null when the job has none.
   */
  onEvidence?: (log: EvidenceLog | null) => void;
  /** True from the moment a run is started until it (and any confirmation) ends. */
  onActiveChange?: (active: boolean) => void;
}) {
  const { t } = useAppI18n();
  const apiClient = useApiClient();
  const [files, setFiles] = useState<File[]>([]);
  const [maxSessions, setMaxSessions] = useState("4");
  const [perWave, setPerWave] = useState("5");
  const [timeoutMinutes, setTimeoutMinutes] = useState("60");
  const [holdout, setHoldout] = useState<string>(HOLDOUT_FROM_FILE);
  const [starting, setStarting] = useState(false);
  // "How answer generated": the explanations file is fetched on the first click.
  const [explained, setExplained] = useState<string | null>(null);
  const [explanations, setExplanations] = useState<{
    jobId: string;
    byId: Record<string, GoldSetExplanation>;
  } | null>(null);
  const [explainLoading, setExplainLoading] = useState(false);
  const [explainError, setExplainError] = useState<string | null>(null);
  const [startError, setStartError] = useState<string | null>(null);
  const [job, setJob] = useState<GoldSetJob | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [applying, setApplying] = useState(false);
  const [confirming, setConfirming] = useState(false);
  // Closed by default: a gold set can have a hundred questions.
  const [questionsOpen, setQuestionsOpen] = useState(false);

  // The presigned URL changes on every poll, so the ontology is fetched once per
  // completed job, not once per URL.
  const autoModifiedCallback = useRef(onAutoModifiedOntology);
  autoModifiedCallback.current = onAutoModifiedOntology;
  const autoModifiedUrl = useRef<{
    ontology?: string;
    r2rml?: string;
    ontologyBefore?: string;
  }>({});
  autoModifiedUrl.current =
    job?.status === "completed"
      ? {
          ontology: job.downloads?.ontologyUrl,
          r2rml: job.downloads?.r2rmlUrl,
          ontologyBefore: job.downloads?.ontologyBeforeUrl,
        }
      : {};
  const autoModifiedJob =
    job?.status === "completed" && job.downloads?.ontologyUrl
      ? job.jobId
      : null;
  useEffect(() => {
    const notify = autoModifiedCallback.current;
    if (!notify) return;
    const {
      ontology: url,
      r2rml: r2rmlUrl,
      ontologyBefore: beforeUrl,
    } = autoModifiedUrl.current;
    if (!autoModifiedJob || !url) {
      notify(null);
      return;
    }
    let cancelled = false;
    Promise.all([
      fetchTurtleFromUrl(url),
      r2rmlUrl ? fetchTurtleFromUrl(r2rmlUrl) : Promise.resolve(undefined),
      // The starting ontology is optional: without it the page compares with
      // the proposal as saved, so a failed fetch must not hide the result.
      beforeUrl
        ? fetchTurtleFromUrl(beforeUrl).catch(() => undefined)
        : Promise.resolve(undefined),
    ])
      .then(([turtle, r2rml, beforeTurtle]) => {
        if (!cancelled)
          autoModifiedCallback.current?.({ turtle, r2rml, beforeTurtle });
      })
      .catch((e: Error) => {
        if (!cancelled) autoModifiedCallback.current?.({ error: e.message });
      });
    return () => {
      cancelled = true;
    };
  }, [autoModifiedJob]);

  // The job's query log, for the citations on the page. Fetched once per job,
  // like the auto-modified files (the presigned URL changes on every poll).
  const evidenceCallback = useRef(onEvidence);
  evidenceCallback.current = onEvidence;
  const evidenceUrl = useRef<string | undefined>(undefined);
  evidenceUrl.current =
    job?.status === "completed" ? job.downloads?.evidenceUrl : undefined;
  const evidenceJob =
    job?.status === "completed" && job.downloads?.evidenceUrl
      ? job.jobId
      : null;
  useEffect(() => {
    const notify = evidenceCallback.current;
    if (!notify) return;
    const url = evidenceUrl.current;
    if (!evidenceJob || !url) {
      notify(null);
      return;
    }
    let cancelled = false;
    fetchTurtleFromUrl(url)
      .then((text) => {
        if (!cancelled) evidenceCallback.current?.(parseEvidence(text));
      })
      .catch(() => {
        if (!cancelled) evidenceCallback.current?.(null);
      });
    return () => {
      cancelled = true;
    };
  }, [evidenceJob]);

  // Whether the proposal as saved is from before or after the latest result.
  const stateCallback = useRef(onAutoModificationState);
  stateCallback.current = onAutoModificationState;
  const autoModificationState = autoModifiedJob
    ? job?.applied
      ? "after"
      : "before"
    : null;
  useEffect(() => {
    stateCallback.current?.(autoModificationState);
  }, [autoModificationState]);

  const load = useCallback(
    async (jobId: string) => {
      try {
        setJob(
          await getGoldSetValidationJob(
            apiClient,
            namespaceId,
            proposalId,
            jobId,
          ),
        );
      } catch {
        // A job that no longer exists (or a transient error) leaves the last view.
      }
    },
    [apiClient, namespaceId, proposalId],
  );

  useEffect(() => {
    const saved = window.localStorage.getItem(goldSetJobStorageKey(proposalId));
    if (saved) void load(saved);
  }, [proposalId, load]);

  const explanationsUrl =
    job?.status === "completed" ? job.downloads?.explanationsUrl : undefined;
  const explainJobId = job?.jobId;
  function explain(questionId: string) {
    setExplained(questionId);
    if (
      explanations?.jobId === explainJobId ||
      !explanationsUrl ||
      !explainJobId
    )
      return;
    setExplainLoading(true);
    setExplainError(null);
    fetchJsonFromUrl(explanationsUrl)
      .then((raw) =>
        setExplanations({
          jobId: explainJobId,
          byId: parseGoldSetExplanations(raw),
        }),
      )
      .catch((e: Error) => setExplainError(e.message))
      .finally(() => setExplainLoading(false));
  }
  const active = goldSetJobIsActive(job);
  const activeCallback = useRef(onActiveChange);
  activeCallback.current = onActiveChange;
  const busy = active || starting;
  useEffect(() => {
    activeCallback.current?.(busy);
  }, [busy]);
  const jobId = job?.jobId;
  useEffect(() => {
    if (!active || !jobId) return;
    const timer = window.setInterval(() => void load(jobId), POLL_MS);
    return () => window.clearInterval(timer);
  }, [active, jobId, load]);

  async function start() {
    const file = files[0];
    if (!file) return;
    setStarting(true);
    setStartError(null);
    try {
      const created = await startGoldSetValidation(
        apiClient,
        namespaceId,
        proposalId,
        await file.text(),
        {
          maxSessions: Number(maxSessions),
          timeoutMinutes: Number(timeoutMinutes),
          holdoutPercent: holdoutPercentOf(holdout),
          hypothesesPerWave: Number(perWave),
        },
      );
      window.localStorage.setItem(
        goldSetJobStorageKey(proposalId),
        created.jobId,
      );
      setJob(created);
      setFiles([]);
      onDialogDismiss();
    } catch (e) {
      setStartError((e as Error).message);
    } finally {
      setStarting(false);
    }
  }

  async function apply() {
    if (!job) return;
    setApplying(true);
    setActionError(null);
    try {
      await applyGoldSetResult(apiClient, namespaceId, proposalId, job.jobId);
      await load(job.jobId);
      onApplied();
    } catch (e) {
      setActionError((e as Error).message);
    } finally {
      setApplying(false);
    }
  }

  async function confirm() {
    if (!job) return;
    setConfirming(true);
    setActionError(null);
    try {
      await startGoldSetConfirmation(
        apiClient,
        namespaceId,
        proposalId,
        job.jobId,
      );
      await load(job.jobId);
    } catch (e) {
      setActionError((e as Error).message);
    } finally {
      setConfirming(false);
    }
  }

  const holdoutOptions = [
    { value: HOLDOUT_FROM_FILE, label: t("As marked in the file") },
    ...HOLDOUT_PERCENTS.map((p) =>
      p === 0
        ? {
            value: "0",
            label: t("None (0%): every question is shown to the agent"),
          }
        : {
            value: String(p),
            label: t("{percent}% of the questions, chosen at random", {
              percent: p,
            }),
          },
    ),
  ];
  const sessions = Number(maxSessions);
  const minutes = Number(timeoutMinutes);
  const sessionsInvalid =
    !Number.isInteger(sessions) || sessions < 1 || sessions > 10;
  const minutesInvalid =
    !Number.isInteger(minutes) || minutes < 5 || minutes > 240;
  const wave = Number(perWave);
  const perWaveInvalid = !Number.isInteger(wave) || wave < 1 || wave > 10;
  const conf = job?.confirmation;
  const confirmationRunning = !!conf && !TERMINAL.includes(conf.status);

  return (
    <>
      <Modal
        visible={dialogOpen}
        onDismiss={onDialogDismiss}
        header={t("Update Ontology wrt Competency Questions")}
        footer={
          <Box float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button variant="link" onClick={onDialogDismiss}>
                {t("Cancel")}
              </Button>
              <Button
                variant="primary"
                onClick={start}
                loading={starting}
                disabled={
                  !files.length ||
                  sessionsInvalid ||
                  minutesInvalid ||
                  perWaveInvalid
                }
              >
                {t("Start")}
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="m">
          <Box variant="p">
            {t(
              "An agent edits this proposal's ontology and R2RML until COA answers every train competency question correctly. Holdout questions are only measured. The proposal is not changed until you apply the result.",
            )}
          </Box>
          <FormField
            label={t("Competency questions (YAML)")}
            description={t(
              "Questions with their expected answers. See docs/design/validate-via-gold-set.md for the format.",
            )}
          >
            <FileUpload
              value={files}
              onChange={({ detail }) => setFiles(detail.value)}
              accept=".yaml,.yml"
              i18nStrings={{
                uploadButtonText: () => t("Choose file"),
                dropzoneText: () => t("Drop a YAML file to upload"),
                removeFileAriaLabel: () => t("Remove file"),
                errorIconAriaLabel: t("Error"),
              }}
            />
          </FormField>
          <FormField
            label={t("Holdout questions")}
            description={t(
              "Questions kept from the agent, to measure whether the update works on questions it never saw. A percentage draws a new random holdout for this run.",
            )}
            warningText={
              holdout === "0"
                ? t(
                    "With no holdout, nothing measures whether the update works beyond these questions, so overfitting will not show.",
                  )
                : undefined
            }
          >
            <Select
              selectedOption={
                holdoutOptions.find((o) => o.value === holdout) ??
                holdoutOptions[0]
              }
              onChange={({ detail }) =>
                setHoldout(detail.selectedOption.value ?? HOLDOUT_FROM_FILE)
              }
              options={holdoutOptions}
            />
          </FormField>
          <FormField
            label={t("Agent sessions (at most)")}
            errorText={sessionsInvalid ? t("Enter 1 to 10") : undefined}
          >
            <Input
              type="number"
              value={maxSessions}
              onChange={({ detail }) => setMaxSessions(detail.value)}
            />
          </FormField>
          <FormField
            label={t("Hypotheses per wave")}
            description={t(
              "Each wave scores every hypothesis on all train questions and keeps at most the best one. More per wave lets the agent compare more alternatives before committing, but each one costs a scoring of every train question.",
            )}
            errorText={perWaveInvalid ? t("Enter 1 to 10") : undefined}
          >
            <Input
              type="number"
              value={perWave}
              onChange={({ detail }) => setPerWave(detail.value)}
            />
          </FormField>
          <FormField
            label={t("Time limit (minutes)")}
            errorText={minutesInvalid ? t("Enter 5 to 240") : undefined}
          >
            <Input
              type="number"
              value={timeoutMinutes}
              onChange={({ detail }) => setTimeoutMinutes(detail.value)}
            />
          </FormField>
          {startError && <Alert type="error">{startError}</Alert>}
        </SpaceBetween>
      </Modal>

      {job && (
        <Container
          header={
            <Header
              variant="h2"
              description={[
                job.goldSetName,
                job.holdoutPercent === undefined
                  ? t("holdout as marked in the file")
                  : job.holdoutPercent === 0
                    ? t("no holdout")
                    : t("random {percent}% holdout", {
                        percent: job.holdoutPercent,
                      }),
                job.hypothesesPerWave
                  ? t("{count} hypotheses per wave", {
                      count: job.hypothesesPerWave,
                    })
                  : undefined,
              ]
                .filter(Boolean)
                .join(" · ")}
              actions={
                job.status === "completed" && (
                  <SpaceBetween direction="horizontal" size="xs">
                    <ButtonWithHint
                      onClick={confirm}
                      loading={confirming}
                      disabled={confirmationRunning}
                      hint={t(
                        "Replays the competency questions through the real deployment instead of the in-process check: it creates a throwaway namespace, registers the same database, induces a proposal, swaps in the auto-modified ontology and R2RML, accepts it, asks every competency question through the normal query API (all tiers and guardrails), then deletes the namespace. Your proposal is not changed. It takes about as long as setting up a namespace, and registering the source rewrites the database secret's access policy.",
                      )}
                    >
                      {t("Confirm in scratch namespace")}
                    </ButtonWithHint>
                    <Button
                      variant="primary"
                      onClick={apply}
                      loading={applying}
                      disabled={readOnly || !!job.applied}
                    >
                      {job.applied
                        ? t("Applied")
                        : t("Apply auto-modified ontology")}
                    </Button>
                  </SpaceBetween>
                )
              }
            >
              {t("Update Ontology wrt Competency Questions")}
            </Header>
          }
        >
          <SpaceBetween size="m">
            <StatusIndicator type={statusType(job.status)}>
              {job.status === "completed" || job.status === "failed"
                ? job.status
                : `${job.status}: ${job.phase ?? ""}`}
            </StatusIndicator>
            {job.error && <Alert type="error">{job.error}</Alert>}
            {actionError && (
              <Alert
                type="error"
                dismissible
                onDismiss={() => setActionError(null)}
              >
                {actionError}
              </Alert>
            )}
            <KeyValuePairs
              columns={4}
              items={[
                {
                  label: t("Train passed"),
                  value: passCount(
                    job.trainPassedBefore,
                    job.trainPassedAfter,
                    job.trainCount,
                  ),
                },
                {
                  label: t("Holdout passed"),
                  value: passCount(
                    job.holdoutPassedBefore,
                    job.holdoutPassedAfter,
                    job.holdoutCount,
                  ),
                },
                {
                  label: t("Triples changed"),
                  value:
                    job.triplesAdded === undefined
                      ? "–"
                      : `+${job.triplesAdded} / −${job.triplesRemoved ?? 0}`,
                },
                {
                  label: t("Downloads"),
                  value: job.downloads ? (
                    <SpaceBetween direction="horizontal" size="xs">
                      {job.downloads.ontologyUrl && (
                        <Link href={job.downloads.ontologyUrl} external>
                          ontology.ttl
                        </Link>
                      )}
                      {job.downloads.r2rmlUrl && (
                        <Link href={job.downloads.r2rmlUrl} external>
                          r2rml.ttl
                        </Link>
                      )}
                      {job.downloads.diffUrl && (
                        <Link href={job.downloads.diffUrl} external>
                          {t("diff")}
                        </Link>
                      )}
                      {job.downloads.reportUrl && (
                        <Link href={job.downloads.reportUrl} external>
                          {t("report")}
                        </Link>
                      )}
                      {job.downloads.transcriptUrl && (
                        <Link href={job.downloads.transcriptUrl} external>
                          transcript.log
                        </Link>
                      )}
                      {job.downloads.evidenceUrl && (
                        <Link href={job.downloads.evidenceUrl} external>
                          {t("query log")}
                        </Link>
                      )}
                    </SpaceBetween>
                  ) : (
                    "–"
                  ),
                },
              ]}
            />
            {job.status === "completed" &&
              job.downloads?.ontologyBeforeUrl &&
              job.downloads?.r2rmlBeforeUrl &&
              job.downloads.ontologyUrl &&
              job.downloads.r2rmlUrl && (
                <SpaceBetween size="xs">
                  <GoldSetFileDiff
                    title={t("Ontology diff: original and auto-modified")}
                    beforeUrl={job.downloads.ontologyBeforeUrl}
                    afterUrl={job.downloads.ontologyUrl}
                  />
                  <GoldSetFileDiff
                    title={t("R2RML diff: original and auto-modified")}
                    beforeUrl={job.downloads.r2rmlBeforeUrl}
                    afterUrl={job.downloads.r2rmlUrl}
                  />
                </SpaceBetween>
              )}
            {conf && (
              <Alert
                type={
                  conf.status === "completed"
                    ? "success"
                    : conf.status === "failed"
                      ? "error"
                      : "info"
                }
                header={t("Scratch-namespace confirmation: {status}", {
                  status: conf.status,
                })}
              >
                {conf.error ??
                  (conf.status === "completed"
                    ? t(
                        "Train {train} / {trainTotal}, holdout {holdout} / {holdoutTotal}",
                        {
                          train: conf.trainPassed ?? 0,
                          trainTotal: job.trainCount ?? 0,
                          holdout: conf.holdoutPassed ?? 0,
                          holdoutTotal: job.holdoutCount ?? 0,
                        },
                      )
                    : conf.phase)}
              </Alert>
            )}
            {(!!job.sessions?.length || job.status === "running") && (
              <Table
                variant="embedded"
                header={
                  <Header
                    variant="h3"
                    counter={
                      job.sessions?.length
                        ? `(${job.sessions.length})`
                        : undefined
                    }
                  >
                    {t("kiro-cli runs")}
                  </Header>
                }
                items={sessionRows(job.sessions ?? [])}
                wrapLines
                empty={
                  <Box textAlign="center" color="text-body-secondary">
                    {t(
                      "Scoring your current ontology against the competency questions. kiro-cli starts when that finishes.",
                    )}
                  </Box>
                }
                columnDefinitions={[
                  {
                    id: "session",
                    header: "#",
                    cell: (s) => (s.isTotal ? "" : (s.session ?? "")),
                  },
                  {
                    id: "kind",
                    header: t("Run"),
                    cell: (s) =>
                      s.isTotal ? (
                        <Box fontWeight="bold">{t("Total")}</Box>
                      ) : (
                        sessionKindText(s.kind, t)
                      ),
                  },
                  {
                    id: "status",
                    header: t("Status"),
                    cell: (s) => {
                      if (s.isTotal) return "";
                      const st = s.status ?? "done";
                      return (
                        <StatusIndicator type={SESSION_STATUS_TYPE[st]}>
                          {sessionStatusText(st, t)}
                        </StatusIndicator>
                      );
                    },
                  },
                  {
                    id: "started",
                    header: t("Started"),
                    cell: (s) =>
                      s.isTotal
                        ? ""
                        : s.startedAt
                          ? new Date(s.startedAt).toLocaleTimeString()
                          : "–",
                  },
                  {
                    id: "duration",
                    header: t("Duration"),
                    cell: (s) =>
                      s.isTotal ? (
                        <Box fontWeight="bold">
                          {formatDuration(
                            sessionTotals(job.sessions ?? [], Date.now())
                              .seconds,
                          )}
                        </Box>
                      ) : (
                        formatDuration(sessionSeconds(s, Date.now()))
                      ),
                  },
                  {
                    id: "cost",
                    header: t("Cost"),
                    cell: (s) => {
                      const credits = s.isTotal
                        ? sessionTotals(job.sessions ?? [], Date.now()).credits
                        : s.credits;
                      if (credits == null) return "–";
                      const text = t("{credits} credits ({cost})", {
                        credits: credits.toFixed(2),
                        cost: creditsCostText(credits),
                      });
                      return s.isTotal ? (
                        <Box fontWeight="bold">{text}</Box>
                      ) : (
                        text
                      );
                    },
                  },
                  {
                    id: "train",
                    header: t("Train passed"),
                    cell: (s) => (s.isTotal ? "" : (s.trainPassed ?? "–")),
                  },
                  {
                    id: "holdout",
                    header: t("Holdout passed"),
                    cell: (s) => (s.isTotal ? "" : (s.holdoutPassed ?? "–")),
                  },
                  {
                    id: "summary",
                    header: t("Summary"),
                    cell: (s) => s.summary ?? "",
                  },
                ]}
              />
            )}
            {(!!job.hypotheses?.length ||
              (job.status === "running" && !!job.sessions?.length)) && (
              <GoldSetHypotheses hypotheses={job.hypotheses ?? []} />
            )}
            {!!job.questions?.length && (
              <ExpandableSection
                headerText={t("Questions")}
                headerCounter={`(${job.questions.length})`}
                headerDescription={questionsSummary(job.questions, t)}
                expanded={questionsOpen}
                onChange={({ detail }) => setQuestionsOpen(detail.expanded)}
              >
                <Table
                  variant="embedded"
                  items={job.questions}
                  wrapLines
                  columnDefinitions={[
                    { id: "id", header: "ID", cell: (q) => q.id },
                    {
                      id: "split",
                      header: t("Split"),
                      cell: (q) => q.split,
                    },
                    {
                      id: "question",
                      header: t("Question"),
                      cell: (q) => q.question ?? "",
                    },
                    {
                      id: "expected",
                      header: t("Expected"),
                      cell: (q) => expectedText(q, t),
                    },
                    {
                      id: "generated",
                      header: t("Generated"),
                      cell: (q) => q.generated ?? "",
                    },
                    {
                      id: "before",
                      header: t("Before"),
                      cell: (q) => (
                        <StatusIndicator
                          type={q.passedBefore ? "success" : "error"}
                        >
                          {q.passedBefore ? t("Pass") : t("Fail")}
                        </StatusIndicator>
                      ),
                    },
                    {
                      id: "after",
                      header: t("After"),
                      cell: (q) => (
                        <StatusIndicator
                          type={q.passedAfter ? "success" : "error"}
                        >
                          {q.passedAfter ? t("Pass") : t("Fail")}
                        </StatusIndicator>
                      ),
                    },
                    {
                      id: "reason",
                      header: t("Reason"),
                      cell: (q) => q.reason ?? "",
                    },
                    {
                      id: "how",
                      header: t("How answer generated"),
                      cell: (q) =>
                        explanationsUrl ? (
                          <Button
                            variant="inline-link"
                            onClick={() => explain(q.id)}
                          >
                            {t("Explain")}
                          </Button>
                        ) : (
                          "–"
                        ),
                    },
                  ]}
                />
              </ExpandableSection>
            )}
          </SpaceBetween>
        </Container>
      )}
      {explained && (
        <HowGenerated
          questionId={explained}
          explanation={
            explanations?.jobId === explainJobId
              ? explanations?.byId[explained]
              : undefined
          }
          loading={explainLoading}
          error={explainError}
          onDismiss={() => setExplained(null)}
        />
      )}
    </>
  );
}
