# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate via Gold Set routes (mounted under ``/ontology/proposals``).

The work itself runs in the dedicated gold-set Fargate task; these routes store
the request, launch the task, report the job, and apply its result. See
:mod:`coa_ontology.gold_set_jobs` and ``docs/design/validate-via-gold-set.md``.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime
from typing import Any

import yaml
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from coa_ontology import dynamo_store
from coa_ontology import gold_set_jobs as jobs
from coa_ontology.gold_set_headers import API_URL_HEADER, CALLER_EMAIL_HEADER, CALLER_TOKEN_HEADER

_log = logging.getLogger(__name__)
router = APIRouter()

_CLOSED = {"accepted", "rejected", "accepting", "embeddings_sync"}
_TERMINAL = {"completed", "failed"}
# The worker heartbeats every 4 minutes; Fargate start plus image pull takes a few.
CONFIRMATION_STALE_SECONDS = 15 * 60


class StartGoldSetRequest(BaseModel):
    """Body of ``POST /{proposal_id}/gold-set/validate``."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    upload_id: str = Field(alias="uploadId")
    max_sessions: int = Field(default=4, ge=1, le=10, alias="maxSessions")
    timeout_minutes: int = Field(default=60, ge=5, le=240, alias="timeoutMinutes")
    holdout_percent: int | None = Field(default=None, ge=0, le=80, alias="holdoutPercent")
    hypotheses_per_wave: int = Field(default=5, ge=1, le=10, alias="hypothesesPerWave")


def _proposal(proposal_id: str, namespace: str) -> dict[str, Any]:
    item = dynamo_store.get_proposal_by_id(proposal_id, namespace=namespace, hydrate_turtle=False)
    if not item:
        raise HTTPException(404, f"Proposal '{proposal_id}' not found")
    return item


def _uuid(value: str, what: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError) as e:
        raise HTTPException(400, f"{what} must be a UUID") from e


def _job(proposal_id: str, job_id: str, namespace: str) -> dict[str, Any]:
    job = jobs.get_job(namespace, _uuid(job_id, "jobId"))
    if not job or job.get("proposal_id") != proposal_id:
        raise HTTPException(404, "Gold set job not found")
    return job


def check_gold_set_yaml(text: str, holdout_percent: int | None = None) -> tuple[str, int, int]:
    """Light structural check of a gold set: ``(name, train, holdout)``; the worker validates fully.

    With ``holdout_percent`` the counts are those of the random split the worker will draw,
    and the file's own ``split`` values are ignored.
    """
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise HTTPException(422, f"The gold set is not valid YAML: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("questions"), list) or not data["questions"]:
        raise HTTPException(422, "A gold set is a mapping with a non-empty 'questions' list")
    if not isinstance(data.get("name"), str) or not data["name"].strip():
        raise HTTPException(422, "A gold set needs a 'name'")
    ids, holdout = set(), 0
    for i, q in enumerate(data["questions"]):
        if not isinstance(q, dict) or not isinstance(q.get("question"), str) or not q.get("id"):
            raise HTTPException(422, f"Question {i + 1} needs an 'id' and a 'question'")
        if q["id"] in ids:
            raise HTTPException(422, f"Duplicate question id {q['id']!r}")
        ids.add(q["id"])
        holdout += q.get("split") == "holdout"
    if holdout_percent is not None:
        if len(ids) < 2 and holdout_percent > 0:
            raise HTTPException(422, "A random holdout needs at least two questions")
        holdout = jobs.holdout_size(len(ids), holdout_percent)
    train = len(ids) - holdout
    if train == 0:
        raise HTTPException(422, "A gold set needs at least one train question")
    return data["name"].strip()[:200], train, holdout


@router.post("/{proposal_id}/gold-set/upload-url")
def get_gold_set_upload_url(proposal_id: str, namespace: str = "default"):
    """Create-only presigned PUT for a gold set YAML."""
    _proposal(proposal_id, namespace)
    upload_id = str(uuid.uuid4())
    return {"uploadId": upload_id, "putUrl": jobs.presign_upload_put(namespace, proposal_id, upload_id)}


@router.post("/{proposal_id}/gold-set/validate", status_code=202)
def start_gold_set_validation(proposal_id: str, body: StartGoldSetRequest, namespace: str = "default"):
    """Store the job and launch the gold-set task."""
    item = _proposal(proposal_id, namespace)
    if item.get("status") in _CLOSED:
        raise HTTPException(409, f"Cannot validate a {item['status']} proposal; it is no longer editable")
    if str(item.get("source_type", "STRUCTURED")).upper() != "STRUCTURED":
        raise HTTPException(422, "Validate via Gold Set needs a structured (database) proposal")
    if not item.get("r2rml_s3_key") and not item.get("r2rml_turtle"):
        raise HTTPException(422, "The proposal has no R2RML mappings")
    upload_id = _uuid(body.upload_id, "uploadId")
    key = jobs.upload_key(namespace, proposal_id, upload_id)
    size = jobs.object_size(key)
    if size is None:
        raise HTTPException(400, "No uploaded gold set found for this uploadId; PUT it to the upload URL first")
    if size > jobs.MAX_GOLD_SET_BYTES:
        raise HTTPException(422, f"The gold set is larger than {jobs.MAX_GOLD_SET_BYTES} bytes")
    name, n_train, n_holdout = check_gold_set_yaml(jobs.get_text(key) or "", body.holdout_percent)

    job_id = str(uuid.uuid4())
    record = {
        "job_id": job_id,
        "proposal_id": proposal_id,
        "status": "pending",
        "phase": "starting the task",
        "gold_set_key": key,
        "gold_set_name": name,
        "train_count": n_train,
        "holdout_count": n_holdout,
        "max_sessions": body.max_sessions,
        "timeout_minutes": body.timeout_minutes,
        "wave_size": body.hypotheses_per_wave,
        "applied": False,
    }
    if body.holdout_percent is not None:
        record["holdout_percent"] = body.holdout_percent
    jobs.create_job(namespace, job_id, record)
    try:
        task_arn = jobs.launch_task("validate", namespace, proposal_id, job_id)
    except jobs.TaskNotConfigured as e:
        jobs.update_job(namespace, job_id, {"status": "failed", "error": str(e)})
        raise HTTPException(503, str(e)) from e
    except Exception as e:  # noqa: BLE001 — reported on the job, and as a 503
        _log.exception("gold set task launch failed for job %s", job_id)
        jobs.update_job(
            namespace, job_id, {"status": "failed", "error": f"Could not start the task: {type(e).__name__}"}
        )
        raise HTTPException(503, "Could not start the gold set task. Retry the request.") from e
    jobs.update_job(namespace, job_id, {"task_arn": task_arn})
    return {"jobId": job_id, "proposalId": proposal_id, "status": "pending", "createdAt": jobs.now()}


def _show_answer(answer: Any) -> str:
    """A gold answer as text: rows joined with ``; ``, cells and set members with ``, ``."""
    if isinstance(answer, list):
        if answer and all(isinstance(r, list) for r in answer):
            return "; ".join(", ".join(str(c) for c in r) for r in answer)
        return ", ".join(str(c) for c in answer)
    return str(answer)


def expected_answers(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each question's ``match``, ``expectedAnswer`` and ``tolerance``, read from the job's gold set.

    Read from the uploaded file rather than stored on the job, so jobs run before
    this field existed show it too. A missing or unreadable file shows none.
    """
    if not job.get("questions") or not job.get("gold_set_key"):
        return {}
    try:
        data = yaml.safe_load(jobs.get_text(job["gold_set_key"]) or "") or {}
    except Exception:  # noqa: BLE001 — the view stays useful without the answers
        _log.warning("could not read the gold set of job %s", job.get("job_id"), exc_info=True)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for q in data.get("questions") or []:
        if not isinstance(q, dict) or "id" not in q:
            continue
        match = str(q.get("match") or "exact")
        entry: dict[str, Any] = {"match": match}
        if match != "refusal" and q.get("answer") is not None:
            entry["expectedAnswer"] = _show_answer(q["answer"])
        if q.get("tolerance"):
            entry["tolerance"] = float(q["tolerance"])
        out[str(q["id"])] = entry
    return out


def _ensure_explanations(namespace: str, proposal_id: str, job_id: str, questions: list[dict[str, Any]]) -> None:
    """Build the per-question explanations once, from the job's updated ontology and R2RML.

    Best effort: a job without files, or one the explainer cannot read, simply has no
    explanations link, and the job view is unaffected.
    """
    import json

    key = jobs.artifact_key(namespace, proposal_id, job_id, "explanations")
    if not questions or jobs.object_size(key) is not None:
        return
    onto = jobs.get_text(jobs.artifact_key(namespace, proposal_id, job_id, "ontology"))
    r2rml = jobs.get_text(jobs.artifact_key(namespace, proposal_id, job_id, "r2rml"))
    if not onto or not r2rml:
        return
    try:
        from coa_ontology.gold_set_explain import explain_job

        raw = jobs.get_text(jobs.artifact_key(namespace, proposal_id, job_id, "writerContext"))
        writer = json.loads(raw) if raw else None
        jobs.put_text(key, json.dumps(explain_job(questions, onto, r2rml, writer)), jobs.ARTIFACTS["explanations"][1])
    except Exception:  # noqa: BLE001 — never fail the job view over an explanation
        _log.warning("gold_set_explanations_failed job=%s", job_id, exc_info=True)


def job_view(job: dict[str, Any], namespace: str) -> dict[str, Any]:
    """The job in its wire shape (camelCase, per the Smithy model)."""
    expected = expected_answers(job)
    out: dict[str, Any] = {
        "jobId": job["job_id"],
        "proposalId": job["proposal_id"],
        "status": job.get("status", "pending"),
        "createdAt": job.get("created_at", ""),
        "updatedAt": job.get("updated_at"),
        "phase": job.get("phase"),
        "error": job.get("error"),
        "goldSetName": job.get("gold_set_name"),
        "holdoutPercent": _int(job.get("holdout_percent")),
        "hypothesesPerWave": _int(job.get("wave_size")),
        "trainCount": _int(job.get("train_count")),
        "holdoutCount": _int(job.get("holdout_count")),
        "trainPassedBefore": _int(job.get("train_passed_before")),
        "holdoutPassedBefore": _int(job.get("holdout_passed_before")),
        "trainPassedAfter": _int(job.get("train_passed_after")),
        "holdoutPassedAfter": _int(job.get("holdout_passed_after")),
        "sessions": [
            _compact(
                {
                    "session": _int(s.get("session")),
                    "kind": s.get("kind"),
                    "status": _session_status(s, job),
                    "startedAt": s.get("started_at"),
                    "exitCode": _int(s.get("rc")),
                    "summary": s.get("summary"),
                    "trainPassed": _int(s.get("train_passed")),
                    "holdoutPassed": _int(s.get("holdout_passed")),
                    "seconds": _int(s.get("seconds")),
                    "credits": None if s.get("millicredits") is None else int(s["millicredits"]) / 1000,
                }
            )
            for s in job.get("sessions") or []
        ],
        "hypotheses": [
            _compact(
                {
                    "id": h.get("id"),
                    "session": _int(h.get("session")),
                    "at": h.get("at"),
                    "outcome": h.get("outcome"),
                    "note": h.get("note"),
                    "tested": _int(h.get("tested")),
                    "rechecked": _int(h.get("rechecked")),
                    "gained": list(h.get("gained") or []),
                    "lost": list(h.get("lost") or []),
                    "changed": list(h.get("changed") or []),
                    "changedCount": _int(h.get("changed_count")),
                    "problems": list(h.get("problems") or []),
                    "trainPassedAfter": _int(h.get("train_passed_after")),
                    "wave": _int(h.get("wave")),
                    "score": _int(h.get("score")),
                    "baseScore": _int(h.get("base_score")),
                    "confirmScore": _int(h.get("confirm_score")),
                    "confirmBaseScore": _int(h.get("confirm_base_score")),
                    "outcomeDetail": h.get("outcome_detail") or None,
                }
            )
            for h in job.get("hypotheses") or []
        ],
        "questions": [
            _compact(
                {
                    **expected.get(str(q.get("id")), {}),
                    "id": q.get("id"),
                    "split": q.get("split"),
                    "question": q.get("question"),
                    "passedBefore": bool(q.get("passed_before")),
                    "passedAfter": bool(q.get("passed_after")),
                    "reason": q.get("reason"),
                    "sql": q.get("sql"),
                    "generated": q.get("generated"),
                }
            )
            for q in job.get("questions") or []
        ],
        "triplesAdded": _int(job.get("triples_added")),
        "triplesRemoved": _int(job.get("triples_removed")),
        "applied": bool(job.get("applied")),
    }
    if out["status"] in ("completed", "failed"):
        ns, pid, jid = namespace, job["proposal_id"], job["job_id"]
        completed = out["status"] == "completed"
        if completed:
            _ensure_explanations(ns, pid, jid, out["questions"])
        downloads = {}
        for name in jobs.ARTIFACTS:
            key = jobs.artifact_key(ns, pid, jid, name)
            # A completed job always has the required files; anything else (the inputs,
            # the transcript, or any file of a failed job) is linked only when it exists.
            if (completed and name in jobs.REQUIRED_ARTIFACTS) or jobs.object_size(key) is not None:
                downloads[f"{name}Url"] = jobs.presign_get(key)
        if downloads:
            out["downloads"] = downloads
    conf = _sweep_confirmation(job, namespace)
    if isinstance(conf, dict):
        out["confirmation"] = {
            "status": conf.get("status", "pending"),
            "phase": conf.get("phase"),
            "trainPassed": _int(conf.get("train_passed")),
            "holdoutPassed": _int(conf.get("holdout_passed")),
            "error": conf.get("error"),
            "scratchNamespaceId": conf.get("scratch_namespace_id"),
        }
    return {k: v for k, v in out.items() if v is not None}


def _sweep_confirmation(job: dict[str, Any], namespace: str) -> dict[str, Any] | None:
    """The job's confirmation, marked failed when its task stopped heartbeating."""
    conf = job.get("confirmation")
    if not isinstance(conf, dict) or conf.get("status") in _TERMINAL:
        return conf
    try:
        age = (datetime.now(UTC) - datetime.fromisoformat(str(job.get("updated_at")))).total_seconds()
    except (TypeError, ValueError):
        return conf
    if age < CONFIRMATION_STALE_SECONDS:
        return conf
    conf = {**conf, "status": "failed", "error": "The confirmation task stopped (restarted or timed out)"}
    try:
        jobs.update_job(namespace, job["job_id"], {"confirmation": conf})
    except Exception:  # noqa: BLE001 — the next read retries
        _log.exception("could not mark the stale confirmation of job %s", job.get("job_id"))
    job["confirmation"] = conf
    return conf


def _session_status(session: dict[str, Any], job: dict[str, Any]) -> str:
    """A run's status; one still open when its job has ended was cut off (``stopped``)."""
    status = str(session.get("status") or "done")  # rows from before statuses were kept
    if status in ("running", "checking") and job.get("status") in _TERMINAL:
        return "stopped"
    return status


def _compact(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _int(value: Any) -> int | None:
    return None if value is None else int(value)


@router.get("/{proposal_id}/gold-set/jobs/{job_id}")
def get_gold_set_validation_job(proposal_id: str, job_id: str, namespace: str = "default"):
    """The job's progress and result."""
    return job_view(_job(proposal_id, job_id, namespace), namespace)


@router.post("/{proposal_id}/gold-set/jobs/{job_id}/apply")
def apply_gold_set_result(proposal_id: str, job_id: str, namespace: str = "default"):
    """Save the fixed ontology and R2RML as a new revision of the proposal (a console Save)."""
    from coa_ontology.proposals import UpdateProposalRequest, update_proposal

    job = _job(proposal_id, job_id, namespace)
    if job.get("status") != "completed":
        raise HTTPException(409, "The job has not completed")
    onto = jobs.get_text(jobs.artifact_key(namespace, proposal_id, job["job_id"], "ontology"))
    r2rml = jobs.get_text(jobs.artifact_key(namespace, proposal_id, job["job_id"], "r2rml"))
    if not onto or not r2rml:
        raise HTTPException(409, "The job's fixed ontology is missing")
    # The same validation and storage path as a console Save (Turtle parses, R2RML
    # table names are SQL identifiers, the proposal is still editable).
    result = update_proposal(
        UpdateProposalRequest(proposal_id=proposal_id, ontology_turtle=onto, r2rml_turtle=r2rml), namespace=namespace
    )
    if not isinstance(result, dict):  # an error response (e.g. 503) from the save path
        return result
    jobs.update_job(namespace, job["job_id"], {"applied": True})
    return {"proposalId": proposal_id, "status": result.get("status", "updated")}


@router.post("/{proposal_id}/gold-set/jobs/{job_id}/confirm", status_code=202)
def start_gold_set_confirmation(
    proposal_id: str,
    job_id: str,
    namespace: str = "default",
    caller_token: str | None = Header(default=None, alias=CALLER_TOKEN_HEADER),
    caller_email: str | None = Header(default=None, alias=CALLER_EMAIL_HEADER),
    api_url: str | None = Header(default=None, alias=API_URL_HEADER),
):
    """Launch a scratch-namespace confirmation of a completed job, acting as the caller."""
    job = _job(proposal_id, job_id, namespace)
    if job.get("status") != "completed":
        raise HTTPException(409, "The job has not completed")
    conf = _sweep_confirmation(job, namespace)
    if isinstance(conf, dict) and conf.get("status") not in _TERMINAL:
        raise HTTPException(409, "A confirmation of this job is already running")
    api_url = api_url or os.getenv("GOLD_SET_API_URL", "")
    if not caller_token or not caller_email or not api_url:
        raise HTTPException(
            400, "The confirmation needs the caller's token and email (send the request through the API)"
        )
    secret_arn = jobs.store_caller_token(f"{job['job_id']}-{uuid.uuid4().hex[:8]}", caller_token)
    confirmation = {"status": "pending", "phase": "starting the task"}
    jobs.update_job(namespace, job["job_id"], {"confirmation": confirmation})
    try:
        jobs.launch_task(
            "confirm",
            namespace,
            proposal_id,
            job["job_id"],
            {
                "GOLD_SET_CALLER_TOKEN_SECRET_ARN": secret_arn,
                "GOLD_SET_OWNER_EMAIL": caller_email,
                "GOLD_SET_API_URL": api_url,
            },
        )
    except Exception as e:  # noqa: BLE001
        _log.exception("gold set confirmation launch failed for job %s", job_id)
        jobs.delete_caller_token(secret_arn)
        confirmation = {"status": "failed", "error": "Could not start the confirmation task"}
        jobs.update_job(namespace, job["job_id"], {"confirmation": confirmation})
        raise HTTPException(503, "Could not start the confirmation task. Retry the request.") from e
    return {"jobId": job["job_id"], "confirmation": {"status": "pending"}}
