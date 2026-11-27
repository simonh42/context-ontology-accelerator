# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate via Gold Set: job storage, artifacts and task launch.

Shared by the API routes (:mod:`coa_ontology.gold_set_routes`) and the worker that
runs in the dedicated gold-set Fargate task (``coa_gold_set.worker``):

- the job row is an async job of kind ``GOLDSET`` in the ontology-engine table;
- the uploaded gold set and the job's artifacts live in the ontology artifacts
  bucket under ``gold-sets/{namespace}/{proposal}/``;
- the API starts the worker with ``ecs:RunTask`` on the task definition the
  stack names in ``GOLD_SET_*`` environment variables;
- a confirmation acts as the caller, so the caller's ID token is kept in a
  per-job Secrets Manager secret that the worker deletes when it finishes.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any

import boto3

from coa_ontology import dynamo_store

_log = logging.getLogger(__name__)

KIND = "GOLDSET"
PREFIX = "gold-sets"
MAX_GOLD_SET_BYTES = 1_000_000
ARTIFACTS = {
    "ontology": ("fixed/ontology.ttl", "text/turtle"),
    "r2rml": ("fixed/r2rml.ttl", "text/turtle"),
    "diff": ("fixed/changes.diff", "text/plain"),
    "report": ("report.md", "text/markdown"),
    # The inputs, kept so the console can compare them with the fixed files
    # (the proposal itself may have moved on, e.g. after Apply).
    "ontologyBefore": ("before/ontology.ttl", "text/turtle"),
    "r2rmlBefore": ("before/r2rml.ttl", "text/turtle"),
    # The queries and profiles the agent ran, so the console can show what an
    # evidence citation (sql:S9, profile:t.c) points to. Absent for older jobs.
    "evidence": ("evidence.jsonl", "application/x-ndjson"),
    # What kiro-cli did, for diagnosis. Uploaded when the run ends, failed or not.
    "transcript": ("transcript.log", "text/plain"),
    # How each question's SQL follows from the ontology, built when a finished job is
    # first read (gold_set_explain) and kept. Absent until then.
    "explanations": ("explanations.json", "application/json"),
    # What the SQL writer retrieved and was given for each question, written by the
    # worker. The explanations are built from it when it exists.
    "writerContext": ("writer-context.json", "application/json"),
}
# Artifacts every completed job has; the rest exist only for newer jobs.
REQUIRED_ARTIFACTS = ("ontology", "r2rml", "diff", "report")


def _region() -> str:
    return dynamo_store.REGION


def upload_key(namespace: str, proposal_id: str, upload_id: str) -> str:
    """Where an uploaded gold set YAML lives."""
    return f"{PREFIX}/{namespace}/{proposal_id}/uploads/{upload_id}.yaml"


def artifact_key(namespace: str, proposal_id: str, job_id: str, artifact: str) -> str:
    """Where one of a job's artifacts lives."""
    return f"{PREFIX}/{namespace}/{proposal_id}/jobs/{job_id}/{ARTIFACTS[artifact][0]}"


def presign_upload_put(namespace: str, proposal_id: str, upload_id: str, expires_in: int = 600) -> str:
    """Create-only presigned PUT for a gold set upload (callers send ``If-None-Match: *``)."""
    return dynamo_store._get_s3().generate_presigned_url(
        "put_object",
        Params={
            "Bucket": dynamo_store._S3_BUCKET,
            "Key": upload_key(namespace, proposal_id, upload_id),
            "IfNoneMatch": "*",
        },
        ExpiresIn=expires_in,
    )


def presign_get(key: str, expires_in: int = 3600) -> str:
    """Presigned GET for an artifact."""
    return dynamo_store._get_s3().generate_presigned_url(
        "get_object", Params={"Bucket": dynamo_store._S3_BUCKET, "Key": key}, ExpiresIn=expires_in
    )


def object_size(key: str) -> int | None:
    """Size in bytes of an object, or None when it does not exist."""
    from botocore.exceptions import ClientError

    s3 = dynamo_store._get_s3()
    try:
        return int(s3.head_object(Bucket=dynamo_store._S3_BUCKET, Key=key)["ContentLength"])
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def get_text(key: str) -> str | None:
    """A UTF-8 object, or None."""
    return dynamo_store._get_s3_text(key)


def put_text(key: str, text: str, content_type: str) -> None:
    """Write a UTF-8 object."""
    dynamo_store._get_s3().put_object(
        Bucket=dynamo_store._S3_BUCKET, Key=key, Body=text.encode("utf-8"), ContentType=content_type
    )


# ── Holdout split ───────────────────────────────────────────────────────


def holdout_size(n_questions: int, percent: int) -> int:
    """Questions to hold out for ``percent``: rounded half up, leaving at least one train question."""
    return max(0, min(n_questions - 1, (n_questions * percent + 50) // 100))


def choose_holdout(question_ids: list[str], percent: int, seed: str) -> set[str]:
    """The ids held out for a job: a random draw, reproducible from ``seed`` (the job id)."""
    import random

    ids = sorted(question_ids)
    random.Random(seed).shuffle(ids)
    return set(ids[: holdout_size(len(ids), percent)])


# ── Job rows ────────────────────────────────────────────────────────────


def create_job(namespace: str, job_id: str, item: dict[str, Any]) -> None:
    """Write the initial job row."""
    dynamo_store.put_async_job(KIND, job_id, item, namespace=namespace)


def update_job(namespace: str, job_id: str, fields: dict[str, Any]) -> None:
    """Update the job row (also refreshes ``updated_at``, the liveness heartbeat)."""
    dynamo_store.update_async_job(KIND, job_id, fields, namespace=namespace)


def get_job(namespace: str, job_id: str) -> dict[str, Any] | None:
    """Read the job row (a stale non-terminal row is swept to failed)."""
    return dynamo_store.get_async_job(KIND, job_id, namespace=namespace)


def now() -> str:
    """ISO timestamp."""
    return datetime.now(UTC).isoformat()


# ── Task launch ─────────────────────────────────────────────────────────


class TaskNotConfigured(RuntimeError):
    """The deployment did not configure the gold-set task."""


def launch_task(
    mode: str, namespace: str, proposal_id: str, job_id: str, extra_env: dict[str, str] | None = None
) -> str:
    """Start the gold-set worker task; returns the task ARN."""
    cluster = os.getenv("GOLD_SET_CLUSTER_ARN", "")
    task_def = os.getenv("GOLD_SET_TASK_DEFINITION_ARN", "")
    container = os.getenv("GOLD_SET_CONTAINER_NAME", "gold-set")
    subnets = [s for s in os.getenv("GOLD_SET_SUBNETS", "").split(",") if s]
    groups = [s for s in os.getenv("GOLD_SET_SECURITY_GROUPS", "").split(",") if s]
    if not (cluster and task_def and subnets):
        raise TaskNotConfigured("Validate via Gold Set is not configured in this deployment")
    env = {
        "GOLD_SET_MODE": mode,
        "GOLD_SET_NAMESPACE": namespace,
        "GOLD_SET_PROPOSAL_ID": proposal_id,
        "GOLD_SET_JOB_ID": job_id,
        **(extra_env or {}),
    }
    resp = boto3.client("ecs", region_name=_region()).run_task(
        cluster=cluster,
        taskDefinition=task_def,
        launchType="FARGATE",
        count=1,
        networkConfiguration={
            "awsvpcConfiguration": {"subnets": subnets, "securityGroups": groups, "assignPublicIp": "DISABLED"}
        },
        overrides={
            "containerOverrides": [
                {"name": container, "environment": [{"name": k, "value": v} for k, v in env.items()]}
            ]
        },
        startedBy=f"gold-set-{mode}"[:36],
        tags=[{"key": "gold-set-job", "value": job_id}],
    )
    failures = resp.get("failures") or []
    if failures or not resp.get("tasks"):
        raise RuntimeError(f"RunTask failed: {failures[:1]}")
    return str(resp["tasks"][0]["taskArn"])


# ── Caller token for confirmation ───────────────────────────────────────


def _secret_name(job_id: str) -> str:
    # Deliberately outside ``{prefix}-*``, which the serve runtime may read by identity.
    prefix = os.getenv("GOLD_SET_CALLER_TOKEN_PREFIX", "gold-set/coa/caller-token/")
    return f"{prefix}{job_id}"


def store_caller_token(job_id: str, token: str) -> str:
    """Keep the caller's ID token for the confirmation run; returns the secret ARN."""
    sm = boto3.client("secretsmanager", region_name=_region())
    resp = sm.create_secret(
        Name=_secret_name(job_id),
        SecretString=token,
        Description="Caller ID token for one Validate via Gold Set confirmation; deleted when it ends",
        Tags=[{"Key": "gold-set-job", "Value": job_id}],
    )
    return str(resp["ARN"])


def delete_caller_token(secret_arn: str) -> None:
    """Delete the caller-token secret immediately (no recovery window)."""
    boto3.client("secretsmanager", region_name=_region()).delete_secret(
        SecretId=secret_arn, ForceDeleteWithoutRecovery=True
    )
