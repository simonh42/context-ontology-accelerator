# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate via Gold Set: API routes, job storage/launch, and the proxy's confirm-route headers."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

NS = "3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e"
PID = "11111111-2222-4333-8444-555555555555"
UPLOAD = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
GOLD = (
    "name: bp\nquestions:\n  - id: q1\n    question: How many?\n  - id: q2\n    question: Mean?\n    split: holdout\n"
)


class FakeJobs:
    """In-memory stand-in for ``coa_ontology.gold_set_jobs`` storage and launch."""

    client: TestClient
    proposal: dict[str, Any]

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.objects: dict[str, str] = {}
        self.launched: list[tuple] = []
        self.deleted_tokens: list[str] = []
        self.launch_error: Exception | None = None

    def create_job(self, ns: str, job_id: str, item: dict[str, Any]) -> None:
        now = datetime.now(UTC).isoformat()
        self.rows[job_id] = {**item, "created_at": now, "updated_at": now}

    def update_job(self, ns: str, job_id: str, fields: dict[str, Any]) -> None:
        self.rows[job_id].update({**fields, "updated_at": datetime.now(UTC).isoformat()})

    def get_job(self, ns: str, job_id: str) -> dict[str, Any] | None:
        row = self.rows.get(job_id)
        return dict(row) if row else None

    def object_size(self, key: str) -> int | None:
        return len(self.objects[key]) if key in self.objects else None

    def get_text(self, key: str) -> str | None:
        return self.objects.get(key)

    def put_text(self, key: str, text: str, content_type: str) -> None:
        self.objects[key] = text

    def launch_task(self, *args: Any) -> str:
        if self.launch_error:
            raise self.launch_error
        self.launched.append(args)
        return "arn:aws:ecs:us-east-1:111122223333:task/c/abc"

    def store_caller_token(self, name: str, token: str) -> str:
        return f"arn:aws:secretsmanager:us-east-1:111122223333:secret:gold-set/coa-dev/caller-token/{name}"

    def delete_caller_token(self, arn: str) -> None:
        self.deleted_tokens.append(arn)


@pytest.fixture
def env() -> Any:
    from coa_ontology import gold_set_jobs, gold_set_routes

    fake = FakeJobs()
    proposal = {"proposal_id": PID, "status": "pending", "source_type": "STRUCTURED", "r2rml_s3_key": "k"}
    names = [
        "create_job",
        "update_job",
        "get_job",
        "object_size",
        "get_text",
        "put_text",
        "launch_task",
        "store_caller_token",
        "delete_caller_token",
    ]
    patches = [patch.object(gold_set_jobs, n, getattr(fake, n)) for n in names]
    patches.append(patch.object(gold_set_routes.dynamo_store, "get_proposal_by_id", return_value=proposal))
    patches.append(patch.object(gold_set_jobs, "presign_get", side_effect=lambda k, **_: f"https://s3/{k}"))
    patches.append(patch.object(gold_set_jobs, "presign_upload_put", return_value="https://s3/put"))
    for p in patches:
        p.start()
    app = FastAPI()
    app.include_router(gold_set_routes.router, prefix="/ontology/proposals")
    fake.client = TestClient(app)
    fake.proposal = proposal
    fake.objects[gold_set_jobs.upload_key(NS, PID, UPLOAD)] = GOLD
    yield fake
    for p in patches:
        p.stop()


def _start(env: FakeJobs, **body: Any) -> Any:
    return env.client.post(
        f"/ontology/proposals/{PID}/gold-set/validate", params={"namespace": NS}, json={"uploadId": UPLOAD, **body}
    )


def _complete(env: FakeJobs) -> str:
    job_id = _start(env).json()["jobId"]
    env.update_job(
        NS, job_id, {"status": "completed", "questions": [{"id": "q1", "split": "train", "passed_after": True}]}
    )
    return job_id


class TestGoldSetYaml:
    def test_counts_train_and_holdout(self) -> None:
        from coa_ontology.gold_set_routes import check_gold_set_yaml

        assert check_gold_set_yaml(GOLD) == ("bp", 1, 1)

    @pytest.mark.parametrize(
        "text",
        [
            "- just a list",
            "name: x\nquestions: []\n",
            "questions:\n  - {id: a, question: q}\n",
            "name: x\nquestions:\n  - {id: a, question: q}\n  - {id: a, question: r}\n",
            "name: x\nquestions:\n  - {id: a, question: q, split: holdout}\n",
            "name: x\nquestions: [ {id: a, question: q",
        ],
        ids=["not-a-mapping", "no-questions", "no-name", "duplicate-id", "no-train", "bad-yaml"],
    )
    def test_rejects_malformed_gold_sets(self, text: str) -> None:
        from coa_ontology.gold_set_routes import check_gold_set_yaml
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as e:
            check_gold_set_yaml(text)
        assert e.value.status_code == 422


class TestHoldoutSplit:
    @pytest.mark.parametrize(
        ("n", "percent", "expected"),
        [(100, 30, 30), (7, 30, 2), (5, 10, 1), (5, 50, 3), (2, 80, 1), (10, 0, 0), (1, 50, 0)],
    )
    def test_size_rounds_half_up_and_keeps_a_train_question(self, n: int, percent: int, expected: int) -> None:
        from coa_ontology.gold_set_jobs import holdout_size

        assert holdout_size(n, percent) == expected

    def test_choice_is_reproducible_from_the_seed_and_differs_between_jobs(self) -> None:
        from coa_ontology.gold_set_jobs import choose_holdout

        ids = [f"q{i}" for i in range(100)]
        first = choose_holdout(ids, 30, seed="job-a")
        assert len(first) == 30 and first <= set(ids)
        assert choose_holdout(list(reversed(ids)), 30, seed="job-a") == first  # order-independent
        assert choose_holdout(ids, 30, seed="job-b") != first


class TestStart:
    def test_a_random_holdout_is_counted_and_stored(self, env: FakeJobs) -> None:
        resp = _start(env, holdoutPercent=50)
        assert resp.status_code == 202, resp.text
        row = env.rows[resp.json()["jobId"]]
        # GOLD has 2 questions: 50% holds out 1 and the file's own split is ignored.
        assert (row["holdout_percent"], row["train_count"], row["holdout_count"]) == (50, 1, 1)

    def test_a_zero_holdout_trains_on_every_question(self, env: FakeJobs) -> None:
        resp = _start(env, holdoutPercent=0)
        assert resp.status_code == 202, resp.text
        row = env.rows[resp.json()["jobId"]]
        # The file marks one question holdout; 0% overrides it.
        assert (row["holdout_percent"], row["train_count"], row["holdout_count"]) == (0, 2, 0)

    def test_the_file_split_is_used_by_default(self, env: FakeJobs) -> None:
        row = env.rows[_start(env).json()["jobId"]]
        assert "holdout_percent" not in row
        assert (row["train_count"], row["holdout_count"]) == (1, 1)

    @pytest.mark.parametrize("percent", [-1, 81])
    def test_refuses_an_out_of_range_holdout(self, env: FakeJobs, percent: int) -> None:
        assert _start(env, holdoutPercent=percent).status_code == 422

    def test_job_view_reports_the_holdout_percent(self, env: FakeJobs) -> None:
        job_id = _start(env, holdoutPercent=20).json()["jobId"]
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        assert body["holdoutPercent"] == 20

    def test_stores_the_job_and_launches_the_task(self, env: FakeJobs) -> None:
        resp = _start(env, maxSessions=2, timeoutMinutes=30)
        assert resp.status_code == 202, resp.text
        job_id = resp.json()["jobId"]
        row = env.rows[job_id]
        assert (row["train_count"], row["holdout_count"], row["max_sessions"], row["timeout_minutes"]) == (1, 1, 2, 30)
        assert row["task_arn"].startswith("arn:aws:ecs:")
        assert env.launched == [("validate", NS, PID, job_id)]

    def test_requires_an_uploaded_gold_set(self, env: FakeJobs) -> None:
        env.objects.clear()
        assert _start(env).status_code == 400
        assert not env.launched

    @pytest.mark.parametrize("status", ["accepted", "rejected"])
    def test_refuses_a_closed_proposal(self, env: FakeJobs, status: str) -> None:
        env.proposal["status"] = status
        assert _start(env).status_code == 409

    def test_refuses_a_document_proposal(self, env: FakeJobs) -> None:
        env.proposal["source_type"] = "UNSTRUCTURED"
        assert _start(env).status_code == 422

    def test_refuses_a_non_uuid_upload_id(self, env: FakeJobs) -> None:
        resp = env.client.post(
            f"/ontology/proposals/{PID}/gold-set/validate", params={"namespace": NS}, json={"uploadId": "../x"}
        )
        assert resp.status_code == 400

    def test_a_failed_launch_marks_the_job_failed(self, env: FakeJobs) -> None:
        env.launch_error = RuntimeError("boom")
        assert _start(env).status_code == 503
        (row,) = env.rows.values()
        assert row["status"] == "failed"
        assert "boom" not in row["error"]

    def test_an_unconfigured_deployment_is_a_503(self, env: FakeJobs) -> None:
        from coa_ontology.gold_set_jobs import TaskNotConfigured

        env.launch_error = TaskNotConfigured("Validate via Gold Set is not configured in this deployment")
        resp = _start(env)
        assert resp.status_code == 503
        assert "not configured" in resp.json()["detail"]


class TestJobView:
    def test_hypotheses_per_wave_is_stored_and_returned(self, env: FakeJobs) -> None:
        job_id = _start(env, hypothesesPerWave=7).json()["jobId"]
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        assert body["hypothesesPerWave"] == 7
        default = _start(env).json()["jobId"]
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{default}", params={"namespace": NS}).json()
        assert body["hypothesesPerWave"] == 5

    def test_hypotheses_per_wave_out_of_range_is_refused(self, env: FakeJobs) -> None:
        assert _start(env, hypothesesPerWave=11).status_code == 422
        assert _start(env, hypothesesPerWave=0).status_code == 422

    def test_wave_scores_are_returned(self, env: FakeJobs) -> None:
        job_id = _start(env).json()["jobId"]
        env.update_job(
            NS,
            job_id,
            {
                "status": "running",
                "hypotheses": [
                    {
                        "id": "H2",
                        "wave": 1,
                        "outcome": "kept",
                        "score": 62,
                        "base_score": 60,
                        "confirm_score": 61,
                        "confirm_base_score": 59,
                        "outcome_detail": "best of the wave",
                    },
                ],
            },
        )
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        h = body["hypotheses"][0]
        assert (h["wave"], h["score"], h["baseScore"], h["confirmScore"], h["confirmBaseScore"]) == (1, 62, 60, 61, 59)
        assert h["outcomeDetail"] == "best of the wave"

    def test_hypotheses_are_returned_in_camel_case(self, env: FakeJobs) -> None:
        job_id = _start(env).json()["jobId"]
        env.update_job(
            NS,
            job_id,
            {
                "status": "running",
                "hypotheses": [
                    {"id": "H1", "session": 1, "outcome": "kept", "gained": ["q1"], "changed_count": 2},
                    {"id": "H2", "outcome": "invalid", "problems": ["UNSOURCED"], "train_passed_after": 1},
                ],
            },
        )
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        assert body["hypotheses"][0] == {
            "id": "H1",
            "session": 1,
            "outcome": "kept",
            "gained": ["q1"],
            "lost": [],
            "changed": [],
            "changedCount": 2,
            "problems": [],
        }
        assert body["hypotheses"][1]["trainPassedAfter"] == 1

    def test_completed_job_has_downloads_and_camel_case_fields(self, env: FakeJobs) -> None:
        job_id = _complete(env)
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        assert body["status"] == "completed"
        assert body["questions"][0] == {
            "id": "q1",
            "split": "train",
            "passedBefore": False,
            "passedAfter": True,
            "match": "exact",
        }

    def test_question_shows_the_generated_answer(self, env: FakeJobs) -> None:
        job_id = _start(env).json()["jobId"]
        env.update_job(
            NS,
            job_id,
            {"status": "completed", "questions": [{"id": "q1", "split": "train", "generated": "15559"}]},
        )
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        assert body["questions"][0]["generated"] == "15559"
        assert set(body["downloads"]) == {"ontologyUrl", "r2rmlUrl", "diffUrl", "reportUrl"}

    def test_completed_job_links_its_original_files_when_kept(self, env: FakeJobs) -> None:
        from coa_ontology import gold_set_jobs

        job_id = _complete(env)
        for name in ("ontologyBefore", "r2rmlBefore"):
            env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, name)] = "@prefix : <urn:x#> ."
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        assert body["downloads"]["ontologyBeforeUrl"].endswith(f"/jobs/{job_id}/before/ontology.ttl")
        assert body["downloads"]["r2rmlBeforeUrl"].endswith(f"/jobs/{job_id}/before/r2rml.ttl")

    def test_completed_job_links_its_query_log_when_kept(self, env: FakeJobs) -> None:
        from coa_ontology import gold_set_jobs

        job_id = _complete(env)
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "evidence")] = '{"kind": "sql", "id": "S1"}\n'
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        assert body["downloads"]["evidenceUrl"].endswith(f"/jobs/{job_id}/evidence.jsonl")

    def test_completed_job_links_its_transcript_when_uploaded(self, env: FakeJobs) -> None:
        from coa_ontology import gold_set_jobs

        job_id = _complete(env)
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "transcript")] = "kiro-cli output"
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        assert body["downloads"]["transcriptUrl"].endswith(f"/jobs/{job_id}/transcript.log")

    def test_first_view_of_a_completed_job_builds_and_links_its_explanations(self, env: FakeJobs) -> None:
        import json

        from coa_ontology import gold_set_jobs

        job_id = _start(env).json()["jobId"]
        env.update_job(
            NS,
            job_id,
            {
                "status": "completed",
                "questions": [
                    {
                        "id": "q1",
                        "split": "train",
                        "question": "How many?",
                        "sql": "SELECT COUNT(*) FROM t",
                        "passed_after": True,
                    }
                ],
            },
        )
        onto = "@prefix owl: <http://www.w3.org/2002/07/owl#> . <urn:T> a owl:Class ."
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "ontology")] = onto
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "r2rml")] = "@prefix rr: <urn:rr#> ."
        url = f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}"
        body = env.client.get(url, params={"namespace": NS}).json()
        assert body["downloads"]["explanationsUrl"].endswith(f"/jobs/{job_id}/explanations.json")
        stored = json.loads(env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "explanations")])
        assert stored["q1"]["steps"][0]["title"].startswith("1.")

    def test_explanations_use_the_writer_context_the_worker_saved(self, env: FakeJobs) -> None:
        import json

        from coa_ontology import gold_set_jobs

        job_id = _start(env).json()["jobId"]
        env.update_job(
            NS,
            job_id,
            {
                "status": "completed",
                "questions": [{"id": "q1", "split": "train", "question": "How many?", "sql": "SELECT COUNT(*) FROM t"}],
            },
        )
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "ontology")] = (
            "@prefix owl: <http://www.w3.org/2002/07/owl#> . <urn:T> a owl:Class ."
        )
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "r2rml")] = "@prefix rr: <urn:rr#> ."
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "writerContext")] = json.dumps(
            {"q1": {"retrieved": ["t", "u"], "expanded": ["t", "u"], "steps": [], "prompt": "t: id"}}
        )
        env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS})
        stored = json.loads(env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "explanations")])
        assert stored["q1"]["promptContext"] == "t: id"
        assert stored["q1"]["steps"][1]["title"] == "2. Retrieval: what the SQL writer was offered"

    def test_a_job_without_files_has_no_explanations_and_still_loads(self, env: FakeJobs) -> None:
        job_id = _complete(env)
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}).json()
        assert "explanationsUrl" not in body["downloads"]

    def test_failed_job_links_only_its_transcript(self, env: FakeJobs) -> None:
        from coa_ontology import gold_set_jobs

        job_id = _start(env).json()["jobId"]
        env.update_job(NS, job_id, {"status": "failed", "error": "RuntimeError: boom"})
        url = f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}"
        assert "downloads" not in env.client.get(url, params={"namespace": NS}).json()
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "transcript")] = "kiro-cli output"
        body = env.client.get(url, params={"namespace": NS}).json()
        assert set(body["downloads"]) == {"transcriptUrl"}

    def test_questions_carry_their_expected_answers_from_the_gold_set(self, env: FakeJobs) -> None:
        from coa_ontology import gold_set_jobs

        key = gold_set_jobs.upload_key(NS, PID, UPLOAD)
        env.objects[key] = (
            "name: g\nquestions:\n"
            "  - {id: q1, question: 'n?', answer: 2137, match: number}\n"
            "  - {id: q2, question: 'm?', answer: [[female, 121.8], [male, 126.7]], match: rows, tolerance: 0.1}\n"
            "  - {id: r1, question: 'x?', match: refusal, split: holdout}\n"
        )
        job_id = _start(env).json()["jobId"]
        env.update_job(
            NS,
            job_id,
            {"status": "completed", "questions": [{"id": i, "split": "train"} for i in ("q1", "q2", "r1", "gone")]},
        )
        qs = {
            q["id"]: q
            for q in env.client.get(
                f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS}
            ).json()["questions"]
        }
        assert (qs["q1"]["expectedAnswer"], qs["q1"]["match"]) == ("2137", "number")
        assert "tolerance" not in qs["q1"]
        assert (qs["q2"]["expectedAnswer"], qs["q2"]["tolerance"]) == ("female, 121.8; male, 126.7", 0.1)
        assert qs["r1"]["match"] == "refusal" and "expectedAnswer" not in qs["r1"]
        assert "expectedAnswer" not in qs["gone"]  # not in the file: shown without one

    def test_an_unreadable_gold_set_leaves_the_questions_without_answers(self, env: FakeJobs) -> None:
        from coa_ontology import gold_set_jobs

        job_id = _complete(env)
        env.objects[gold_set_jobs.upload_key(NS, PID, UPLOAD)] = "questions: [unclosed"
        body = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS})
        assert body.status_code == 200
        assert "expectedAnswer" not in body.json()["questions"][0]

    def test_runs_are_listed_with_status_and_an_open_run_of_an_ended_job_is_stopped(self, env: FakeJobs) -> None:
        job_id = _start(env).json()["jobId"]
        runs = [
            {
                "session": 1,
                "kind": "start",
                "status": "done",
                "rc": 0,
                "seconds": 61,
                "summary": "s",
                "train_passed": 1,
                "holdout_passed": 0,
                "started_at": "2026-11-23T18:30:00+00:00",
            },
            {"session": 2, "kind": "feedback", "status": "running", "started_at": "2026-11-23T18:32:00+00:00"},
            {"session": 3, "summary": "old row", "train_passed": 1, "holdout_passed": 0},
        ]
        env.update_job(NS, job_id, {"status": "running", "sessions": runs})
        url = f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}"
        live = env.client.get(url, params={"namespace": NS}).json()["sessions"]
        assert live[0] == {
            "session": 1,
            "kind": "start",
            "status": "done",
            "startedAt": "2026-11-23T18:30:00+00:00",
            "exitCode": 0,
            "summary": "s",
            "trainPassed": 1,
            "holdoutPassed": 0,
            "seconds": 61,
        }
        assert live[1] == {
            "session": 2,
            "kind": "feedback",
            "status": "running",
            "startedAt": "2026-11-23T18:32:00+00:00",
        }
        assert live[2]["status"] == "done"  # rows from before statuses were kept
        env.update_job(NS, job_id, {"status": "failed"})
        ended = env.client.get(url, params={"namespace": NS}).json()["sessions"]
        assert ended[1]["status"] == "stopped"

    def test_a_job_of_another_proposal_is_not_found(self, env: FakeJobs) -> None:
        job_id = _complete(env)
        env.rows[job_id]["proposal_id"] = "other"
        resp = env.client.get(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}", params={"namespace": NS})
        assert resp.status_code == 404


class TestApply:
    def test_saves_the_fixed_ontology_through_update_proposal(self, env: FakeJobs) -> None:
        from coa_ontology import gold_set_jobs

        job_id = _complete(env)
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "ontology")] = "@prefix : <urn:x#> ."
        env.objects[gold_set_jobs.artifact_key(NS, PID, job_id, "r2rml")] = (
            "@prefix rr: <http://www.w3.org/ns/r2rml#> ."
        )
        with patch("coa_ontology.proposals.update_proposal", return_value={"status": "updated"}) as update:
            resp = env.client.post(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}/apply", params={"namespace": NS})
        assert resp.status_code == 200, resp.text
        req = update.call_args.args[0]
        assert (req.proposal_id, req.ontology_turtle) == (PID, "@prefix : <urn:x#> .")
        assert env.rows[job_id]["applied"] is True

    def test_refuses_an_unfinished_job(self, env: FakeJobs) -> None:
        job_id = _start(env).json()["jobId"]
        resp = env.client.post(f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}/apply", params={"namespace": NS})
        assert resp.status_code == 409


class TestConfirm:
    HEADERS = {
        "X-Coa-Caller-Token": "caller-id-token-xyz",
        "X-Coa-Caller-Email": "a@example.com",
        "X-Coa-Api-Url": "https://api.example.com/prod/",
    }

    def _confirm(self, env: FakeJobs, job_id: str, headers: dict[str, str] | None = None) -> Any:
        return env.client.post(
            f"/ontology/proposals/{PID}/gold-set/jobs/{job_id}/confirm",
            params={"namespace": NS},
            headers=self.HEADERS if headers is None else headers,
        )

    def test_launches_with_the_caller_token_secret_and_api_url(self, env: FakeJobs) -> None:
        job_id = _complete(env)
        assert self._confirm(env, job_id).status_code == 202
        mode, _, _, jid, extra = env.launched[-1]
        assert (mode, jid) == ("confirm", job_id)
        assert extra["GOLD_SET_API_URL"] == "https://api.example.com/prod/"
        assert extra["GOLD_SET_OWNER_EMAIL"] == "a@example.com"
        assert "caller-id-token-xyz" not in json.dumps(extra)  # only the secret's ARN travels
        assert env.rows[job_id]["confirmation"]["status"] == "pending"

    def test_needs_the_proxy_headers(self, env: FakeJobs) -> None:
        job_id = _complete(env)
        assert self._confirm(env, job_id, headers={}).status_code == 400
        assert not [x for x in env.launched if x[0] == "confirm"]

    def test_one_confirmation_at_a_time(self, env: FakeJobs) -> None:
        job_id = _complete(env)
        self._confirm(env, job_id)
        assert self._confirm(env, job_id).status_code == 409

    def test_a_stale_confirmation_is_failed_and_can_be_rerun(self, env: FakeJobs) -> None:
        from coa_ontology.gold_set_routes import CONFIRMATION_STALE_SECONDS

        job_id = _complete(env)
        self._confirm(env, job_id)
        old = datetime.now(UTC) - timedelta(seconds=CONFIRMATION_STALE_SECONDS + 60)
        env.rows[job_id]["updated_at"] = old.isoformat()
        assert self._confirm(env, job_id).status_code == 202

    def test_a_failed_launch_deletes_the_token(self, env: FakeJobs) -> None:
        job_id = _complete(env)
        env.launch_error = RuntimeError("boom")
        assert self._confirm(env, job_id).status_code == 503
        assert len(env.deleted_tokens) == 1
        assert env.rows[job_id]["confirmation"]["status"] == "failed"


class TestLaunchTask:
    def test_not_configured_without_the_stack_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_ontology import gold_set_jobs

        for name in ("GOLD_SET_CLUSTER_ARN", "GOLD_SET_TASK_DEFINITION_ARN", "GOLD_SET_SUBNETS"):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(gold_set_jobs.TaskNotConfigured):
            gold_set_jobs.launch_task("validate", NS, PID, "j")

    def test_runs_the_task_privately_with_the_job_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_ontology import gold_set_jobs

        monkeypatch.setenv("GOLD_SET_CLUSTER_ARN", "arn:cluster")
        monkeypatch.setenv("GOLD_SET_TASK_DEFINITION_ARN", "coa-dev-gold-set")
        monkeypatch.setenv("GOLD_SET_SUBNETS", "subnet-a,subnet-b")
        monkeypatch.setenv("GOLD_SET_SECURITY_GROUPS", "sg-1")
        ecs = MagicMock()
        ecs.run_task.return_value = {"tasks": [{"taskArn": "arn:task"}], "failures": []}
        with patch("boto3.client", return_value=ecs):
            assert gold_set_jobs.launch_task("confirm", NS, PID, "j", {"X": "1"}) == "arn:task"
        kw = ecs.run_task.call_args.kwargs
        net = kw["networkConfiguration"]["awsvpcConfiguration"]
        assert (net["subnets"], net["securityGroups"], net["assignPublicIp"]) == (
            ["subnet-a", "subnet-b"],
            ["sg-1"],
            "DISABLED",
        )
        env = {e["name"]: e["value"] for e in kw["overrides"]["containerOverrides"][0]["environment"]}
        assert env == {
            "GOLD_SET_MODE": "confirm",
            "GOLD_SET_NAMESPACE": NS,
            "GOLD_SET_PROPOSAL_ID": PID,
            "GOLD_SET_JOB_ID": "j",
            "X": "1",
        }

    def test_caller_tokens_are_named_outside_the_platform_secret_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_ontology import gold_set_jobs

        monkeypatch.setenv("GOLD_SET_CALLER_TOKEN_PREFIX", "gold-set/coa-dev/caller-token/")
        sm = MagicMock()
        sm.create_secret.return_value = {"ARN": "arn:s"}
        with patch("boto3.client", return_value=sm):
            gold_set_jobs.store_caller_token("j-1", "tok")
        assert sm.create_secret.call_args.kwargs["Name"] == "gold-set/coa-dev/caller-token/j-1"


class TestProxyConfirmHeaders:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://ontology-engine.ns:8001")
        monkeypatch.setenv("ALLOWED_ORIGIN", "https://app.example.com")

    def _forward(self, resource: str, path: str, rc: dict[str, Any]) -> dict[str, str]:
        from coa_ontology import api_proxy_handler

        response = MagicMock(status=202)
        response.read.return_value = b"{}"
        response.__enter__ = MagicMock(return_value=response)
        response.__exit__ = MagicMock(return_value=False)
        event = {
            "httpMethod": "POST",
            "resource": resource,
            "path": path,
            "pathParameters": {"namespaceId": NS, "proposalId": PID, "jobId": "j"},
            "headers": {"Authorization": "Bearer tok", "X-Coa-Api-Url": "https://evil.example/"},
            "requestContext": {"authorizer": {"email": "a@example.com"}, **rc},
            "body": "{}",
        }
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            api_proxy_handler._forward(event, timeout=5)
        return {k.lower(): v for k, v in urlopen.call_args.args[0].header_items()}

    def test_confirm_forwards_caller_and_the_api_url_the_caller_used(self) -> None:
        path = f"/namespaces/{NS}/proposals/{PID}/gold-set/jobs/j/confirm"
        rc = {"domainName": "abc.execute-api.us-east-1.amazonaws.com", "path": f"/prod{path}"}
        headers = self._forward(
            "/namespaces/{namespaceId}/proposals/{proposalId}/gold-set/jobs/{jobId}/confirm", path, rc
        )
        assert headers["x-coa-caller-token"] == "tok"
        assert headers["x-coa-caller-email"] == "a@example.com"
        assert headers["x-coa-api-url"] == "https://abc.execute-api.us-east-1.amazonaws.com/prod/"

    def test_other_routes_forward_no_credentials(self) -> None:
        path = f"/namespaces/{NS}/proposals/{PID}/gold-set/jobs/j/apply"
        rc = {"domainName": "abc.execute-api.us-east-1.amazonaws.com", "path": f"/prod{path}"}
        headers = self._forward(
            "/namespaces/{namespaceId}/proposals/{proposalId}/gold-set/jobs/{jobId}/apply", path, rc
        )
        assert not {k for k in headers if k.startswith("x-coa-")}
