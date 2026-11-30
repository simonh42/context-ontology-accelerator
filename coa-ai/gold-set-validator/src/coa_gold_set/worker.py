# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Entry point of the gold-set Fargate task (``python -m coa_gold_set.worker``).

The ontology engine's API stores a job and starts this task with
``GOLD_SET_MODE`` (``validate`` or ``confirm``), ``GOLD_SET_NAMESPACE``,
``GOLD_SET_PROPOSAL_ID`` and ``GOLD_SET_JOB_ID``. The task reports progress on
the job row (which also serves as its liveness heartbeat) and writes artifacts
to the ontology artifacts bucket (see ``coa_ontology.gold_set_jobs``).

- ``validate`` runs the harness on the proposal's ontology with COA's own
  executor and writes the updated ontology, its diff and the report.
- ``confirm`` runs the scratch-namespace confirmation of a completed job as the
  caller whose token the API stored, then deletes that token.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import traceback
from pathlib import Path
from typing import Any

import boto3

from .answers import format_generated
from .gold_set import GoldSet
from .logs import configure as configure_logs
from .r2rml_sources import datasource_ids

HEARTBEAT_SECONDS = 240


class _Heartbeat:
    """Refreshes the job row's ``updated_at`` so a long session is not swept as dead."""

    def __init__(self, beat) -> None:  # noqa: ANN001
        """Call ``beat`` every few minutes until stopped."""
        self._beat = beat
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            with contextlib.suppress(Exception):  # a missed beat is retried next time
                self._beat()


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


def _secret_value(arn: str) -> str:
    region = os.environ.get("AWS_REGION", "us-east-1")
    return str(boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=arn)["SecretString"])


HYPOTHESIS_POLL_SECONDS = 15
MAX_HYPOTHESES = 80  # the job row is one DynamoDB item (400 KB)
MAX_NOTE_CHARS = 1500  # the console shows the start and opens the rest in a pop-up


def _hypothesis_rows(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The hypothesis log, trimmed to fit the job row."""
    rows = []
    for e in entries[-MAX_HYPOTHESES:]:
        changed = list(e.get("changed") or [])
        row = {
            "id": e.get("hypothesis"),
            "session": e.get("session"),
            "at": e.get("at"),
            "outcome": e.get("outcome"),
            "note": " ".join(str(e.get("note") or "").split())[:MAX_NOTE_CHARS],
            "tested": len(e.get("tested") or []),
            "rechecked": len(e.get("guarded") or []),
            "gained": list(e.get("gained") or [])[:60],
            "lost": list(e.get("lost") or [])[:60],
            "changed": [c.rsplit("/", 1)[0] for c in changed if "/" not in c][:12] or changed[:12],
            "changed_count": len(changed),
            "problems": [str(x)[:240] for x in (e.get("invalid") or [])[:4]],
            "train_passed_after": e.get("train_passed_after"),
            "wave": e.get("wave"),
            "score": e.get("score"),
            "base_score": e.get("base_score"),
            "confirm_score": e.get("confirm_score"),
            "confirm_base_score": e.get("confirm_base_score"),
            "outcome_detail": str(e.get("outcome_detail") or "")[:300],
        }
        rows.append({k: v for k, v in row.items() if v not in (None, [], "")})
    return rows


class _HypothesisFeed:
    """Publishes the hypothesis log to the job row while the agent works, so the console shows it live."""

    def __init__(self, path: Path, publish) -> None:  # noqa: ANN001
        """Watch ``path`` (hypotheses.jsonl) and call ``publish(rows)`` whenever it grows."""
        self._path = path
        self._publish = publish
        self._seen = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> _HypothesisFeed:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self.poll()  # the last tries of the final run

    def poll(self) -> None:
        """Publish the log if it changed since the last call."""
        try:
            lines = [ln for ln in self._path.read_text("utf-8").splitlines() if ln.strip()]
        except OSError:
            return
        if len(lines) == self._seen:
            return
        entries = []
        for ln in lines:
            with contextlib.suppress(ValueError):
                entries.append(json.loads(ln))
        self._publish(_hypothesis_rows(entries))
        self._seen = len(lines)

    def _run(self) -> None:
        while not self._stop.wait(HYPOTHESIS_POLL_SECONDS):
            with contextlib.suppress(Exception):  # retried next poll
                self.poll()


def _citable_evidence(log: str) -> str:
    """The sql and profile entries of the harness's evidence log, one JSON object per line."""
    keep = []
    for line in log.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("kind") in ("sql", "profile"):
            keep.append(json.dumps(entry, default=str))
    return "\n".join(keep) + ("\n" if keep else "")


def _session_rows(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per kiro-cli run, including the one still running (no results yet)."""
    rows = []
    for s in sessions:
        finished = "train_passed" in s
        row = {
            "session": s["session"],
            "kind": s.get("kind"),
            "status": s.get("status", "done"),
            "started_at": s.get("started_at"),
            "rc": s.get("rc"),
            "seconds": s.get("seconds"),
            "millicredits": s.get("millicredits"),
            "summary": s.get("summary"),
            "train_passed": len(s["train_passed"]) if finished else None,
            "holdout_passed": len(s["holdout_passed"]) if finished else None,
        }
        rows.append({k: v for k, v in row.items() if v is not None})
    return rows


def _resolve_dialect(target: Any, namespace: str, r2rml: str) -> str:
    """The SQL dialect COA's executor will run, for the agent prompt (the writer resolves its own)."""
    import asyncio

    from .executors import build_executor

    sources = sorted(datasource_ids(r2rml))
    source_id = sources[0] if len(sources) == 1 else ""
    try:
        return asyncio.run(build_executor(target).resolve_target_dialect(namespace, source_id)) or "athena"
    except Exception:  # noqa: BLE001 — only the prompt text depends on it
        traceback.print_exc()
        return "athena"


def run_validate(namespace: str, proposal_id: str, job_id: str) -> None:
    """Update the proposal's ontology against the job's gold set."""
    from coa_ontology import dynamo_store
    from coa_ontology import gold_set_jobs as jobs

    from .executors import PlatformTarget, Target
    from .harness import Budget, Harness

    job = jobs.get_job(namespace, job_id)
    if not job:
        raise RuntimeError(f"job {job_id} not found")
    update = lambda fields: jobs.update_job(namespace, job_id, fields)  # noqa: E731
    update({"status": "running", "phase": "loading the proposal and gold set"})

    gold = _job_gold_set(job, job_id)
    proposal = dynamo_store.get_proposal_by_id(proposal_id, namespace=namespace)
    if not proposal:
        raise RuntimeError("the proposal no longer exists")
    ontology, r2rml = proposal.get("ontology_turtle") or "", proposal.get("r2rml_turtle") or ""
    if not ontology or not r2rml:
        raise RuntimeError("the proposal has no ontology or R2RML")
    # The inputs, for the console's side-by-side comparison with the updated files.
    for name, text in (("ontologyBefore", ontology), ("r2rmlBefore", r2rml)):
        jobs.put_text(jobs.artifact_key(namespace, proposal_id, job_id, name), text, jobs.ARTIFACTS[name][1])

    key_arn = os.environ.get("KIRO_API_KEY_SECRET_ARN", "")
    api_key = _secret_value(key_arn).strip() if key_arn else ""
    if not api_key or api_key.startswith("REPLACE"):
        raise RuntimeError(
            f"the kiro-cli API key secret is empty; put the key in {key_arn or 'KIRO_API_KEY_SECRET_ARN'}"
        )
    os.environ["KIRO_API_KEY"] = api_key

    def on_progress(p: dict[str, Any]) -> None:
        fields = {
            "phase": p["phase"],
            "train_passed_before": p["train_passed_before"],
            "holdout_passed_before": p["holdout_passed_before"],
            "train_passed_after": p["train_passed_after"],
            "holdout_passed_after": p["holdout_passed_after"],
            "sessions": _session_rows(p["sessions"]),
        }
        update({k: v for k, v in fields.items() if v is not None})

    out = Path(tempfile.mkdtemp(prefix=f"gold-set-{job_id}-"))
    region = os.environ.get("AWS_REGION", "us-east-1")
    platform = PlatformTarget(type="platform", namespace=namespace, region=region)
    dialect = _resolve_dialect(Target(executor=platform), namespace, r2rml)
    harness = Harness(
        gold_set=gold,
        target=Target(dialect=dialect, executor=platform),
        ontology_turtle=ontology,
        r2rml_turtle=r2rml,
        out_dir=out / "run",
        budget=Budget(
            max_sessions=int(job.get("max_sessions", 4)), total_seconds=int(job.get("timeout_minutes", 60)) * 60.0
        ),
        sql_model_id=os.environ.get("BEDROCK_MODEL_ID") or None,
        cache_path=out / "embeddings.jsonl",
        wave_size=int(job.get("wave_size", 5)),
        on_progress=on_progress,
    )
    feed = _HypothesisFeed(harness.harness_dir / "hypotheses.jsonl", lambda rows: update({"hypotheses": rows}))
    run = out / "run"
    try:
        with _Heartbeat(lambda: update({"heartbeat": jobs.now()})), feed:
            result = harness.run()
    finally:
        # Uploaded whether the run succeeded or not: a failed run is when it matters most.
        _upload_diagnostics(jobs, run, namespace, proposal_id, job_id)

    fixed = run / "fixed"
    diff = (fixed / "ontology.diff").read_text("utf-8") + (fixed / "r2rml.diff").read_text("utf-8")
    for name, text in (
        ("ontology", (fixed / "ontology.ttl").read_text("utf-8")),
        ("r2rml", (fixed / "r2rml.ttl").read_text("utf-8")),
        ("diff", diff),
        ("report", (run / "report.md").read_text("utf-8")),
    ):
        jobs.put_text(jobs.artifact_key(namespace, proposal_id, job_id, name), text, jobs.ARTIFACTS[name][1])
    before = {r.qid: r for r in result.before.evaluation.results}
    after = {r.qid: r for r in result.after.evaluation.results}
    questions = []
    for q in gold.questions:
        b, a = before.get(q.id), after.get(q.id)
        questions.append(
            {
                "id": q.id,
                "split": q.split.value,
                "question": q.question,
                "passed_before": bool(b and b.passed),
                "passed_after": bool(a and a.passed),
                "reason": (a.reason if a else "")[:500],
                "sql": (a.sql if a else "")[:4000],
                "generated": format_generated(a),
            }
        )
    # Before the job is marked completed: the first read of a completed job builds and keeps
    # its explanations, which must already find this file.
    # What the SQL writer retrieved and was given for each question of the final check;
    # the console's "How answer generated" explanations are built from it.
    writer_context = {r.qid: r.writer for r in result.after.evaluation.results if r.writer}
    if writer_context:
        jobs.put_text(
            jobs.artifact_key(namespace, proposal_id, job_id, "writerContext"),
            json.dumps(writer_context),
            jobs.ARTIFACTS["writerContext"][1],
        )
    update(
        {
            "status": "completed",
            "phase": "done",
            "train_passed_before": len(result.before.train_passed),
            "holdout_passed_before": len(result.before.holdout_passed),
            "train_passed_after": len(result.after.train_passed),
            "holdout_passed_after": len(result.after.holdout_passed),
            "sessions": _session_rows(result.sessions),
            "questions": questions,
            "triples_added": sum(1 for line in diff.splitlines() if line.startswith("+ ")),
            "triples_removed": sum(1 for line in diff.splitlines() if line.startswith("- ")),
        }
    )


def _upload_diagnostics(jobs: Any, run: Path, namespace: str, proposal_id: str, job_id: str) -> None:
    """Upload the run's diagnostics, whether it succeeded or not.

    That is what the agent did (transcript.log), the hypotheses it tried, and the queries
    and profiles its evidence citations point to (evidence.jsonl). The transcript and the
    query log are downloads.
    """
    evidence = run / "harness" / "evidence.jsonl"
    if evidence.exists():
        try:
            jobs.put_text(
                jobs.artifact_key(namespace, proposal_id, job_id, "evidence"),
                _citable_evidence(evidence.read_text("utf-8", errors="replace")),
                jobs.ARTIFACTS["evidence"][1],
            )
        except Exception:  # noqa: BLE001 — never hide the run's own result or error
            traceback.print_exc()
    for name, content_type in (("transcript.log", "text/plain"), ("hypotheses.jsonl", "application/x-ndjson")):
        if not (run / name).exists():
            continue
        key = f"{jobs.PREFIX}/{namespace}/{proposal_id}/jobs/{job_id}/{name}"
        try:
            jobs.put_text(key, (run / name).read_text("utf-8", errors="replace"), content_type)
        except Exception:  # noqa: BLE001 — never hide the run's own result or error
            traceback.print_exc()


def _source_jdbc_configuration(namespace: str, r2rml: str) -> dict[str, Any]:
    """The JDBC configuration of the one source the updated R2RML maps."""
    sources = datasource_ids(r2rml)
    if len(sources) != 1:
        raise RuntimeError(f"the confirmation supports one data source; the R2RML maps {len(sources)}")
    source_id = sources.pop()
    table = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-1")).Table(
        _env("DATA_SOURCES_TABLE")
    )
    item = table.get_item(Key={"PK": f"NS#{namespace}", "SK": f"SRC#{source_id}"}).get("Item")
    if not item:
        raise RuntimeError(f"data source {source_id} not found")
    config = item.get("configuration")
    config = json.loads(config) if isinstance(config, str) else dict(config or {})
    if not config.get("engine") or not config.get("credentialSecretArn"):
        raise RuntimeError("the confirmation supports JDBC sources with a credential secret")
    return config


def run_confirm(namespace: str, proposal_id: str, job_id: str) -> None:
    """Confirm a completed job's updated ontology in a scratch namespace, as the caller."""
    from coa_ontology import gold_set_jobs as jobs

    from .confirm import Confirmation, ConfirmSettings

    secret_arn = _env("GOLD_SET_CALLER_TOKEN_SECRET_ARN")
    state: dict[str, Any] = {"status": "running", "phase": "starting"}

    def save(**fields: Any) -> None:
        state.update({k: v for k, v in fields.items() if v is not None})
        jobs.update_job(namespace, job_id, {"confirmation": dict(state)})

    try:
        save(status="running", phase="loading the auto-modified ontology")
        job = jobs.get_job(namespace, job_id) or {}
        # The same split as the validation run, so the confirmation's counts compare.
        gold = _job_gold_set(job, job_id)
        onto = jobs.get_text(jobs.artifact_key(namespace, proposal_id, job_id, "ontology")) or ""
        r2rml = jobs.get_text(jobs.artifact_key(namespace, proposal_id, job_id, "r2rml")) or ""
        token_dir = Path(tempfile.mkdtemp(prefix="gold-set-token-"))
        token_file = token_dir / "id-token"
        token_file.touch(mode=0o600)
        token_file.write_text(_secret_value(secret_arn), encoding="utf-8")
        settings = ConfirmSettings(
            api_url=_env("GOLD_SET_API_URL"),
            token_file=token_file,
            owner_email=_env("GOLD_SET_OWNER_EMAIL"),
            jdbc_configuration=_source_jdbc_configuration(namespace, r2rml),
            secret_tag_prefix=os.environ.get("RESOURCE_PREFIX", "coa"),
            region=os.environ.get("AWS_REGION", "us-east-1"),
        )

        class _Reporting(Confirmation):
            def _step(self, msg: str) -> None:
                super()._step(msg)
                save(phase=msg[:200], scratch_namespace_id=self.result.namespace_id or None)

        with _Heartbeat(lambda: save()):
            result = _Reporting(settings, gold, onto, r2rml).run()
        train = {q.id for q in gold.train}
        holdout = {q.id for q in gold.holdout}
        passed = set(result.passed)
        save(
            status="failed" if result.error else "completed",
            phase="done",
            error=result.error[:500] or None,
            train_passed=len(passed & train),
            holdout_passed=len(passed & holdout),
        )
    finally:
        try:
            from coa_ontology.gold_set_jobs import delete_caller_token

            delete_caller_token(secret_arn)
        except Exception:  # noqa: BLE001 — the secret holds a short-lived token; logged
            traceback.print_exc()


def _job_gold_set(job: dict[str, Any], job_id: str) -> GoldSet:
    """The job's gold set, re-split at random when it was started with ``holdout_percent``."""
    from coa_ontology import gold_set_jobs as jobs

    from .gold_set import Split

    gold = GoldSet.model_validate(_yaml(jobs.get_text(job["gold_set_key"]) or ""))
    percent = job.get("holdout_percent")
    if percent is None:
        return gold
    held = jobs.choose_holdout([q.id for q in gold.questions], int(percent), seed=job_id)
    questions = [q.model_copy(update={"split": Split.holdout if q.id in held else Split.train}) for q in gold.questions]
    return gold.model_copy(update={"questions": questions})


def _yaml(text: str) -> dict[str, Any]:
    import yaml

    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError("the gold set is not a YAML mapping")
    return data


def main() -> int:
    """Run the mode the API started the task with; record failures on the job."""
    configure_logs()
    mode, ns = _env("GOLD_SET_MODE"), _env("GOLD_SET_NAMESPACE")
    data_role = os.environ.get("GOLD_SET_DATA_ROLE_ARN", "")
    if data_role:
        # Before any AWS client exists: every call in this task, the checker's
        # included, runs as the namespace-tagged data role.
        from .namespace_credentials import install

        install(data_role, ns, os.environ.get("AWS_REGION", "us-east-1"))
    from coa_ontology import gold_set_jobs as jobs

    pid, jid = _env("GOLD_SET_PROPOSAL_ID"), _env("GOLD_SET_JOB_ID")
    try:
        if mode == "validate":
            run_validate(ns, pid, jid)
        elif mode == "confirm":
            run_confirm(ns, pid, jid)
        else:
            raise RuntimeError(f"unknown GOLD_SET_MODE {mode!r}")
        return 0
    except Exception as e:  # noqa: BLE001 — recorded on the job for the UI
        traceback.print_exc()
        message = f"{type(e).__name__}: {e}"[:500]
        if mode == "confirm":
            job = jobs.get_job(ns, jid) or {}
            conf = dict(job.get("confirmation") or {})
            conf.update({"status": "failed", "error": message})
            jobs.update_job(ns, jid, {"confirmation": conf})
        else:
            jobs.update_job(ns, jid, {"status": "failed", "error": message})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
