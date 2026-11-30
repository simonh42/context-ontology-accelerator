// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Validate via Gold Set: fix a proposal's ontology until COA answers a gold set
// of questions correctly (see docs/design/validate-via-gold-set.md).
$version: "2"

namespace com.amazon.semanticcontext.ontologyinduction

use com.amazon.semanticcontext.common#ClientToken
use com.amazon.semanticcontext.common#ConflictError
use com.amazon.semanticcontext.common#NotFoundError
use com.amazon.semanticcontext.common#PresignedUrl
use com.amazon.semanticcontext.common#ServiceUnavailableError
use com.amazon.semanticcontext.common#Uuid
use com.amazon.semanticcontext.common#ValidationError

/// Get a create-only S3 upload URL for a gold set YAML file. Upload the file with
/// an HTTP `PUT`, `Content-Type: application/yaml` and `If-None-Match: *`, then
/// pass `uploadId` to StartGoldSetValidation. A gold set is sent this way rather
/// than inline because the API refuses request bodies over 8 KB.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/gold-set/upload-url", code: 200)
operation GetGoldSetUploadUrl {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid
    }

    output := {
        /// Identifies the upload; pass it to StartGoldSetValidation.
        @required
        uploadId: Uuid

        /// Create-only S3 PUT URL for the gold set YAML (at most 1 MB).
        @required
        putUrl: PresignedUrl
    }

    errors: [
        NotFoundError
        ValidationError
    ]
}

/// Start a Validate via Gold Set job on a pending proposal. A sandboxed agent
/// edits a copy of the proposal's ontology and R2RML until COA's Tier-2
/// NL-to-SQL path answers every train question of the gold set correctly; the
/// job re-checks every candidate itself, on train and holdout questions, and
/// rejects candidates that leak gold answers. The proposal is not changed:
/// call ApplyGoldSetResult to save the result as a new proposal revision.
/// Returns a job handle; poll GetGoldSetValidationJob. Send a `clientToken` to
/// make a retry safe.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/gold-set/validate", code: 202)
operation StartGoldSetValidation {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        /// The `uploadId` from GetGoldSetUploadUrl, after the PUT succeeded.
        @required
        uploadId: Uuid

        /// Most agent sessions to run (default 4).
        @range(min: 1, max: 10)
        maxSessions: Integer

        /// Wall-clock budget for the agent in minutes (default 60).
        @range(min: 5, max: 240)
        timeoutMinutes: Integer

        /// Percentage of the questions to hold out from the agent, chosen at
        /// random for this job; the `split` marked in the file is then ignored.
        /// Omitted: use the file's `split`. At least one question stays in train.
        @range(min: 0, max: 80)
        holdoutPercent: Integer

        /// Hypotheses the agent proposes per wave (default 5). Each wave scores
        /// every one on all train questions and keeps at most the best.
        @range(min: 1, max: 10)
        hypothesesPerWave: Integer

        /// Optional idempotency token. A retry with the same token and the same
        /// parameters within 24 hours returns the original job.
        @idempotencyToken
        clientToken: ClientToken
    }

    output := {
        @required
        jobId: Uuid

        @required
        proposalId: Uuid

        @required
        status: GoldSetJobStatus

        /// Timestamp when the job was created.
        @required
        createdAt: String
    }

    errors: [
        NotFoundError
        ConflictError
        ValidationError
        ServiceUnavailableError
    ]
}

/// Get a Validate via Gold Set job: its progress, and once it finishes, the
/// verdict per question before and after, and download links for the fixed
/// ontology, its diff and the report.
@readonly
@http(method: "GET", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/gold-set/jobs/{jobId}", code: 200)
operation GetGoldSetValidationJob {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        @required
        @httpLabel
        jobId: Uuid
    }

    output := {
        @required
        jobId: Uuid

        @required
        proposalId: Uuid

        @required
        status: GoldSetJobStatus

        /// Timestamp when the job was created.
        @required
        createdAt: String

        /// Timestamp of the job's last progress update.
        updatedAt: String

        /// What the job is doing now, in a few words.
        phase: String

        /// Why the job failed (status `failed`).
        error: String

        /// Gold set name.
        goldSetName: String

        /// The `holdoutPercent` the job was started with; absent when it used
        /// the file's split. Each question's `split` shows where it landed.
        holdoutPercent: Integer

        /// Hypotheses per wave the job was started with; absent for older jobs.
        hypothesesPerWave: Integer

        /// Train questions (shown to the agent).
        trainCount: Integer

        /// Holdout questions (never shown to the agent).
        holdoutCount: Integer

        /// Train questions answered correctly by the input ontology.
        trainPassedBefore: Integer

        /// Holdout questions answered correctly by the input ontology.
        holdoutPassedBefore: Integer

        /// Train questions answered correctly by the best accepted candidate so far.
        trainPassedAfter: Integer

        /// Holdout questions answered correctly by the best accepted candidate so far.
        holdoutPassedAfter: Integer

        /// One entry per agent session.
        sessions: GoldSetSessionList

        /// Every hypothesis the agent tested with `try`, in order, updated while
        /// the job runs.
        hypotheses: GoldSetHypothesisList

        /// One entry per gold question (present once the job completes).
        questions: GoldSetQuestionResultList

        /// Triples the fixed ontology adds to the input (ontology and R2RML).
        triplesAdded: Integer

        /// Triples the fixed ontology removes from the input (ontology and R2RML).
        triplesRemoved: Integer

        /// True once ApplyGoldSetResult saved the result to the proposal.
        applied: Boolean

        /// Presigned download links for the job's artifacts (present once completed).
        downloads: GoldSetDownloads

        /// The scratch-namespace confirmation, once one was started.
        confirmation: GoldSetConfirmation
    }

    errors: [
        NotFoundError
    ]
}

/// Save a completed job's fixed ontology and R2RML to its proposal as a new
/// revision, exactly as a console Save would. The proposal must still be
/// pending; review it and accept it as usual.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/gold-set/jobs/{jobId}/apply", code: 200)
operation ApplyGoldSetResult {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        @required
        @httpLabel
        jobId: Uuid
    }

    output := {
        @required
        proposalId: Uuid

        @required
        status: ProposalStatus
    }

    errors: [
        NotFoundError
        ConflictError
        ValidationError
    ]
}

/// Confirm a completed job's fixed ontology on the real path: in a throw-away
/// namespace the job registers the same data source, induces, replaces the
/// proposal with the fixed ontology, accepts it and asks every gold question
/// through the query API (all tiers, guardrails included), then deletes the
/// namespace. The job acts with the caller's own identity, so it can only do
/// what the caller can; the caller's token is held for the run only. Poll
/// GetGoldSetValidationJob for `confirmation`.
@http(method: "POST", uri: "/namespaces/{namespaceId}/proposals/{proposalId}/gold-set/jobs/{jobId}/confirm", code: 202)
operation StartGoldSetConfirmation {
    input := {
        @required
        @httpLabel
        namespaceId: Uuid

        @required
        @httpLabel
        proposalId: Uuid

        @required
        @httpLabel
        jobId: Uuid
    }

    output := {
        @required
        jobId: Uuid

        @required
        confirmation: GoldSetConfirmation
    }

    errors: [
        NotFoundError
        ConflictError
        ValidationError
        ServiceUnavailableError
    ]
}

/// Lifecycle of a gold set job (and of its confirmation).
enum GoldSetJobStatus {
    /// Queued; the task has not started.
    PENDING = "pending"

    /// Running.
    RUNNING = "running"

    /// Finished. A completed job may still fall short of every train question;
    /// compare `trainPassedAfter` with `trainCount`.
    COMPLETED = "completed"

    /// Failed; see `error`.
    FAILED = "failed"
}

/// One agent session of a gold set job.
/// One kiro-cli run of a gold set job. A row appears when the run starts; the
/// results fields are set once the harness has checked what it changed.
structure GoldSetSession {
    /// 1-based session number.
    @required
    session: Integer

    /// Why the run started: `start` (the first run), `feedback` (resumed with
    /// the harness's verdict on the train questions) or `nudge` (resumed after
    /// the previous run went silent).
    kind: String

    /// `running` (kiro-cli is working), `checking` (the harness is scoring its
    /// changes), `done`, `stalled` (stopped for going silent), `timed_out`
    /// (stopped at the time limit), `failed` (kiro-cli exited with an error) or
    /// `stopped` (the job ended while the run was open).
    status: String

    /// When the run started (ISO 8601).
    startedAt: String

    /// kiro-cli's exit code (-9 timed out, -14 stalled).
    exitCode: Integer

    /// The harness's own verdict on the candidate after the session.
    summary: String

    /// Train questions the candidate answered correctly.
    trainPassed: Integer

    /// Holdout questions the candidate answered correctly.
    holdoutPassed: Integer

    /// Run duration in seconds (kiro-cli only, not the check after it).
    seconds: Integer

    /// What kiro-cli cost in this run, in credits (as kiro-cli metered it; absent
    /// for a run that reported no usage).
    credits: Double
}

/// The sessions of a gold set job.
list GoldSetSessionList {
    member: GoldSetSession
}

/// One hypothesis the agent tested: a change to the ontology, scored against
/// the last kept version on the train questions it should affect.
structure GoldSetHypothesis {
    /// H1, H2, … in the order tested.
    @required
    id: String

    /// The kiro-cli run (session number) it was tested in.
    session: Integer

    /// When it was decided (ISO 8601).
    at: String

    /// `kept` (the best of its wave, with a confirmed gain over the ontology without
    /// it), `outranked` (another hypothesis of the wave scored higher), `rolled back`
    /// (the best of its wave, but no confirmed gain) or `invalid` (a leak, a missing
    /// citation or a validation error).
    outcome: String

    /// The agent's description of the hypothesis.
    note: String

    /// Train questions it was tested on.
    tested: Integer

    /// Passing questions re-checked because the change could break them.
    rechecked: Integer

    /// Questions that passed with it and failed before.
    gained: StringList

    /// Questions that failed with it and passed before.
    lost: StringList

    /// Ontology terms it changed (the first few).
    changed: StringList

    /// How many terms it changed.
    changedCount: Integer

    /// Why it was invalid.
    problems: StringList

    /// Train questions passing with every hypothesis kept so far.
    trainPassedAfter: Integer

    /// The wave it was scored in.
    wave: Integer

    /// Train questions it answered correctly when its wave was scored.
    score: Integer

    /// Train questions the ontology without it answered correctly in the same wave.
    baseScore: Integer

    /// For the best of its wave: its score when re-scored, to confirm the gain.
    confirmScore: Integer

    /// For the best of its wave: the ontology without it, re-scored.
    confirmBaseScore: Integer

    /// Why it was kept or not.
    outcomeDetail: String
}

/// The hypotheses of a gold set job.
list GoldSetHypothesisList {
    member: GoldSetHypothesis
}

/// One gold question's verdict before and after.
structure GoldSetQuestionResult {
    /// Question id from the gold set.
    @required
    id: String

    /// `train` or `holdout`.
    @required
    split: String

    /// The question.
    @required
    question: String

    /// Answered correctly by the input ontology.
    @required
    passedBefore: Boolean

    /// Answered correctly by the fixed ontology.
    @required
    passedAfter: Boolean

    /// Why the fixed ontology's answer passed or failed.
    reason: String

    /// The SQL the fixed ontology's answer ran.
    sql: String

    /// How the answer is scored: `exact`, `number`, `set`, `rows` or `refusal`.
    match: String

    /// The expected answer from the gold set, as text: a value, a list joined
    /// with `, `, or rows joined with `; `. Absent for a `refusal` question,
    /// whose expected outcome is that the question is declined.
    expectedAnswer: String

    /// Allowed difference for numbers (0 when exact).
    tolerance: Double

    /// What the updated ontology's answer returned, as text, or why it returned nothing.
    generated: String
}

/// Per-question verdicts of a gold set job.
list GoldSetQuestionResultList {
    member: GoldSetQuestionResult
}

/// Presigned download links for a gold set job's artifacts (valid for 1 hour).
structure GoldSetDownloads {
    /// The updated ontology Turtle.
    ontologyUrl: PresignedUrl

    /// The updated R2RML Turtle.
    r2rmlUrl: PresignedUrl

    /// Every added and removed triple.
    diffUrl: PresignedUrl

    /// The full report (Markdown).
    reportUrl: PresignedUrl

    /// The ontology Turtle the job started from, for a side-by-side comparison.
    /// Absent for jobs run before it was kept.
    ontologyBeforeUrl: PresignedUrl

    /// The R2RML Turtle the job started from. Absent for jobs run before it was kept.
    r2rmlBeforeUrl: PresignedUrl

    /// The SQL queries and data profiles the agent ran (JSON lines), which the
    /// ontology's evidence citations (sql:S9, profile:table.column) point to.
    /// Absent for jobs run before it was kept.
    evidenceUrl: PresignedUrl

    /// What the kiro-cli agent did (plain text). Present for completed and failed
    /// jobs once the run has ended; a failed job's downloads may hold only this.
    transcriptUrl: PresignedUrl

    /// A JSON object with, for each question, the steps that explain how its SQL
    /// follows from the ontology. Built when a completed job is first read, so it
    /// can be absent while that is not yet done or the job's files cannot be read.
    explanationsUrl: PresignedUrl
}

/// A scratch-namespace confirmation of a gold set job.
structure GoldSetConfirmation {
    /// Confirmation status.
    @required
    status: GoldSetJobStatus

    /// What the confirmation is doing now.
    phase: String

    /// Train questions the deployment answered correctly.
    trainPassed: Integer

    /// Holdout questions the deployment answered correctly.
    holdoutPassed: Integer

    /// Why the confirmation failed.
    error: String

    /// The scratch namespace (deleted when the confirmation ends).
    scratchNamespaceId: String
}
