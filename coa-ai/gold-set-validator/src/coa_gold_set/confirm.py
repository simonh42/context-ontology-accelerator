# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Confirm a fixed ontology on the real path, in a throw-away namespace.

The in-process checker reproduces Tier 2's NL-to-SQL strategy. This confirmation
runs the deployment itself: it creates a scratch namespace, registers the same
database there, lets COA scan, enrich and induce it, replaces the induced
proposal's ontology and R2RML with the fixed ones, accepts the proposal (so
Neptune, OpenSearch and the VKG load it exactly as in production), and asks every
gold question through ``POST /namespaces/{id}/query``: the full tier cascade,
guardrails included. Then it deletes the namespace, unless asked to keep it.

It calls the REST API with YOUR ID token (web app client), read from a file on
every call so a refreshed token is picked up. It also needs AWS credentials that
may tag the database credential secret: registration requires the secret's
``<prefix>:namespace`` tag to list the namespace, so the scratch namespace is
appended to the tag for the run and removed again afterwards.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import boto3
import yaml
from coa_workflow_agents.clients.coa_api_client import CoaApiClient, CoaApiError
from pydantic import BaseModel, ConfigDict

from .gold_set import GoldSet
from .scoring import Answer, score

_INDUCED_PREFIX_RE = re.compile(r"http://coa\.amazon\.com/namespace/([0-9a-f-]{36})/ontology/induced#")
_DATASOURCE_RE = re.compile(r'(coa:datasourceId|<http://coa\.amazon\.com/vocab/coa#datasourceId>)\s+"([^"]+)"')
_NOT_ANSWERABLE_RE = re.compile(r"^NOT_ANSWERABLE_(RANGE|FIELD):")
_SOURCE_READY = {"PENDING_REVIEW"}
_SOURCE_FAILED = {"SCAN_FAILED", "APPROVAL_FAILED", "REJECTED", "DELETE_FAILED"}


class FileTokenProvider:
    """Reads the ID token from a file on every request (never logged)."""

    def __init__(self, path: Path) -> None:
        """Bind the token file."""
        self._path = path

    def get_id_token(self) -> str:
        """The current token."""
        token = self._path.read_text(encoding="utf-8").strip()
        if not token:
            raise RuntimeError(f"{self._path} is empty")
        return token


class ConfirmSettings(BaseModel):
    """Inputs of one confirmation (``confirm.yaml``)."""

    model_config = ConfigDict(extra="forbid")

    api_url: str
    token_file: Path
    owner_email: str
    jdbc_configuration: dict[str, Any]
    secret_tag_prefix: str = "coa"
    region: str = "us-east-1"
    keep_namespace: bool = False
    timeout_s: float = 3600.0


def load_confirm_settings(path: str | Path) -> ConfirmSettings:
    """Parse ``confirm.yaml``."""
    return ConfirmSettings.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


@dataclass
class ConfirmResult:
    """What the deployment answered."""

    namespace_id: str = ""
    source_id: str = ""
    proposal_id: str = ""
    steps: list[str] = field(default_factory=list)
    results: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    deleted: bool = False

    @property
    def passed(self) -> list[str]:
        """Ids of the questions the deployment answered correctly."""
        return [r["qid"] for r in self.results if r["passed"]]

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable form."""
        return {**asdict(self), "passed": self.passed}


def rewrite_for_namespace(ontology: str, r2rml: str, namespace_id: str, source_id: str) -> tuple[str, str]:
    """Point the fixed proposal at the scratch namespace's ontology prefix and source."""
    prefixes = set(_INDUCED_PREFIX_RE.findall(ontology)) | set(_INDUCED_PREFIX_RE.findall(r2rml))
    new_prefix = f"http://coa.amazon.com/namespace/{namespace_id}/ontology/induced#"
    for old in prefixes:
        old_prefix = f"http://coa.amazon.com/namespace/{old}/ontology/induced#"
        ontology, r2rml = ontology.replace(old_prefix, new_prefix), r2rml.replace(old_prefix, new_prefix)
    sources = {m.group(2) for m in _DATASOURCE_RE.finditer(r2rml)}
    if len(sources) > 1:
        raise ValueError(f"the R2RML maps {len(sources)} data sources; confirmation supports one")
    for old in sources:
        r2rml = r2rml.replace(f'"{old}"', f'"{source_id}"')
    return ontology, r2rml


def answer_from_response(response: dict[str, Any]) -> Answer:
    """The query response as a scorable answer (a NOT_ANSWERABLE row is a refusal)."""
    result = response.get("result") or {}
    rows = result.get("resultRows") or []
    sql = result.get("queryUsed") or ""
    if len(rows) == 1 and isinstance(rows[0], dict) and len(rows[0]) == 1:
        value = str(next(iter(rows[0].values())))
        if _NOT_ANSWERABLE_RE.match(value):
            return Answer(sql=sql, error=f"declined: {value}")
    columns = list(rows[0].keys()) if rows and isinstance(rows[0], dict) else []
    return Answer(
        rows=[[r.get(c) for c in columns] for r in rows if isinstance(r, dict)],
        columns=columns,
        sql=sql,
        error="" if rows else f"no rows (tier {result.get('tier')})",
    )


class Confirmation:
    """One scratch-namespace confirmation run."""

    def __init__(self, settings: ConfirmSettings, gold: GoldSet, ontology: str, r2rml: str) -> None:
        """Bind the inputs; nothing is created until :meth:`run`."""
        self.s = settings
        self.gold = gold
        self.ontology = ontology
        self.r2rml = r2rml
        self.client = CoaApiClient(
            base_url=settings.api_url.rstrip("/"), token_provider=FileTokenProvider(settings.token_file)
        )
        self.secrets = boto3.Session(region_name=settings.region).client("secretsmanager")
        self.result = ConfirmResult()
        self._tag_original: str | None = None

    # ── Steps ───────────────────────────────────────────────────────────

    def run(self) -> ConfirmResult:
        """Create, load, ask, and clean up (cleanup runs on failure too)."""
        deadline = time.monotonic() + self.s.timeout_s
        try:
            self._create_namespace()
            self._tag_secret()
            self._register_source(deadline)
            self._induce(deadline)
            self._replace_and_accept(deadline)
            self._ask()
        except Exception as e:  # noqa: BLE001 — reported, then cleaned up
            self.result.error = f"{type(e).__name__}: {e}"
            self._step(f"failed: {self.result.error[:500]}")
        finally:
            self._cleanup()
        return self.result

    def _step(self, msg: str) -> None:
        self.result.steps.append(f"{time.strftime('%H:%M:%S')} {msg}")
        print(f"[confirm] {msg}", flush=True)

    def _create_namespace(self) -> None:
        name = f"gold-set-{time.strftime('%Y%m%d-%H%M%S')}"
        body = {
            "name": name,
            "owner": self.s.owner_email,
            "language": "en",
            "description": "Validate via Gold Set confirmation (scratch; deleted after the run)",
        }
        out = self.client.post_idempotent("/namespaces", body, str(uuid.uuid4()))
        ns = out.get("namespace") or out
        self.result.namespace_id = str(ns.get("namespaceId") or ns.get("id"))
        self._step(f"created namespace {name} ({self.result.namespace_id})")

    def _secret_arn(self) -> str:
        return str(self.s.jdbc_configuration["credentialSecretArn"])

    def _tag_key(self) -> str:
        return f"{self.s.secret_tag_prefix}:namespace"

    def _tag_secret(self) -> None:
        tags = self.secrets.describe_secret(SecretId=self._secret_arn()).get("Tags", [])
        current = next((t["Value"] for t in tags if t["Key"] == self._tag_key()), "")
        self._tag_original = current
        ids = current.split(" ") if current else []
        if len(ids) >= 6:
            raise RuntimeError("the secret's namespace tag already lists 6 namespaces (the maximum)")
        value = " ".join([*ids, self.result.namespace_id])
        self.secrets.tag_resource(SecretId=self._secret_arn(), Tags=[{"Key": self._tag_key(), "Value": value}])
        self._step(f"added the scratch namespace to the secret's {self._tag_key()} tag (was: {current!r})")

    def _register_source(self, deadline: float) -> None:
        ns = self.result.namespace_id
        body = {
            "sourceType": "DATABASE",
            "databaseSource": {"name": "gold-set-confirmation", "jdbcConfiguration": self.s.jdbc_configuration},
        }
        out = self.client.post_idempotent(f"/namespaces/{ns}/sources", body, str(uuid.uuid4()))
        src = out.get("source") or out
        self.result.source_id = str(src.get("sourceId"))
        self._step(f"registered source {self.result.source_id}; waiting for scan and enrichment")
        status = self._poll(
            lambda: self.client.get_source(ns, self.result.source_id),
            lambda s: s.get("status") in _SOURCE_READY,
            lambda s: s.get("status") in _SOURCE_FAILED,
            deadline,
            "source scan",
        )
        self._step(f"source is {status.get('status')}; approving")
        self.client.approve_source(ns, self.result.source_id)
        self._poll(
            lambda: self.client.get_source(ns, self.result.source_id),
            lambda s: s.get("status") == "APPROVED",
            lambda s: s.get("status") in _SOURCE_FAILED,
            deadline,
            "source approve",
        )
        self._step("source approved")

    def _induce(self, deadline: float) -> None:
        ns = self.result.namespace_id
        body = {
            "datasourceIds": [self.result.source_id],
            "ontologyUriPrefix": f"http://coa.amazon.com/namespace/{ns}/ontology/induced#",
            "label": "Gold set confirmation",
        }
        out = self.client.post_idempotent(f"/namespaces/{ns}/induce", body, str(uuid.uuid4()))
        job_id = str(out.get("jobId") or out.get("job_id"))
        self._step(f"induction job {job_id} started")
        job = self._poll(
            lambda: self.client.get_induction_job(ns, job_id),
            lambda j: str(j.get("status", "")).upper() in {"COMPLETED", "INGESTED"},
            lambda j: str(j.get("status", "")).upper() in {"FAILED", "CANCELLED"},
            deadline,
            "induction",
        )
        self.result.proposal_id = str(job.get("proposalId") or job.get("proposal_id") or job_id)
        self._step(f"induced proposal {self.result.proposal_id}")

    def _replace_and_accept(self, deadline: float) -> None:
        ns, pid = self.result.namespace_id, self.result.proposal_id
        onto, r2rml = rewrite_for_namespace(self.ontology, self.r2rml, ns, self.result.source_id)
        # Upload, then point the proposal at the revision: the API's WAF refuses request
        # bodies over 8 KB, so the Turtle cannot travel inline (the console does the same).
        urls = self.client.get_proposal_upload_urls(ns, pid)
        headers = {"If-None-Match": "*"}
        self.client.put_presigned(urls["ontologyPutUrl"], onto.encode(), "text/turtle", extra_headers=headers)
        self.client.put_presigned(urls["r2rmlPutUrl"], r2rml.encode(), "text/turtle", extra_headers=headers)
        self.client.update_proposal(
            ns,
            {
                "proposalId": pid,
                "ontologyUploaded": True,
                "r2rmlUploaded": True,
                "uploadRevisionId": urls["revisionId"],
            },
        )
        self._step("replaced the proposal's ontology and R2RML with the fixed ones; accepting")
        self.client.accept_proposal(ns, pid)
        self._poll(
            lambda: self.client.get_proposal(ns, pid),
            lambda p: str(p.get("status", "")).lower() == "accepted",
            lambda p: str(p.get("status", "")).lower() in {"accept_failed", "rejected"},
            deadline,
            "accept",
        )
        self._step("proposal accepted")

    def _ask(self) -> None:
        ns = self.result.namespace_id
        for q in self.gold.questions:
            try:
                response = self.client.post(f"/namespaces/{ns}/query", {"query": q.question, "includeDebugInfo": True})
                answer = answer_from_response(response)
            except CoaApiError as e:
                answer = Answer(error=f"HTTP {e.status_code}: {e.body[:300]}")
            verdict = score(q, answer)
            self.result.results.append(
                {
                    "qid": q.id,
                    "split": q.split.value,
                    "passed": verdict.passed,
                    "reason": verdict.reason,
                    "sql": answer.sql,
                    "rows": answer.rows[:20],
                    "error": answer.error,
                }
            )
            self._step(f"{q.id}: {'pass' if verdict.passed else 'FAIL'} ({verdict.reason})")

    def _cleanup(self) -> None:
        if self._tag_original is not None:
            try:
                if self._tag_original:
                    self.secrets.tag_resource(
                        SecretId=self._secret_arn(), Tags=[{"Key": self._tag_key(), "Value": self._tag_original}]
                    )
                else:
                    self.secrets.untag_resource(SecretId=self._secret_arn(), TagKeys=[self._tag_key()])
                self._step("restored the secret's namespace tag")
            except Exception as e:  # noqa: BLE001
                self._step(f"could NOT restore the secret's namespace tag ({str(e)[:200]}); restore it by hand")
        if self.result.namespace_id and not self.s.keep_namespace:
            try:
                # COA deletes only an ARCHIVED (or DELETE_FAILED) namespace.
                self.client.update_namespace_status(self.result.namespace_id, "ARCHIVED")
                self.client.delete_namespace(self.result.namespace_id)
                self.result.deleted = True
                self._step("namespace deletion started")
            except Exception as e:  # noqa: BLE001
                self._step(f"could NOT delete namespace {self.result.namespace_id}: {str(e)[:300]}")

    def _poll(self, fetch, done, failed, deadline: float, what: str, interval: float = 15.0) -> dict[str, Any]:  # noqa: ANN001
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = fetch()
            if done(last):
                return last
            if failed(last):
                raise RuntimeError(f"{what} failed: status {last.get('status')}")
            time.sleep(interval)
        raise TimeoutError(f"{what} did not finish in time (last status {last.get('status')})")
