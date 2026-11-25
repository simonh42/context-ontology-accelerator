# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The gold-set Fargate worker: namespace-bound credentials and dialect resolution."""

from __future__ import annotations

import configparser
import json
import shlex
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from coa_gold_set import namespace_credentials, worker

pytestmark = pytest.mark.unit

NS = "553ad8eb-38fc-4351-8432-27dcfbd7f509"
ROLE = "arn:aws:iam::111122223333:role/gold-set-data"


@pytest.fixture
def clean_aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AWS_CONFIG_FILE", "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def test_install_points_every_child_at_the_credential_process(clean_aws_env: None, monkeypatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA_SHOULD_BE_DROPPED")
    config = namespace_credentials.install(ROLE, NS, "us-east-1")
    import os

    assert os.environ["AWS_CONFIG_FILE"] == str(config)
    assert os.environ["AWS_PROFILE"] == namespace_credentials.PROFILE
    assert "AWS_ACCESS_KEY_ID" not in os.environ
    parser = configparser.ConfigParser()
    parser.read(config)
    argv = shlex.split(parser[f"profile {namespace_credentials.PROFILE}"]["credential_process"])
    assert argv[1:] == ["-m", "coa_gold_set.namespace_credentials", ROLE, NS, "us-east-1"]
    assert oct(Path(config).stat().st_mode & 0o777) == "0o600"


def test_credentials_assume_the_data_role_with_the_namespace_session_tag() -> None:
    frozen = MagicMock(access_key="a", secret_key="s", token="t")
    base = MagicMock()
    base.get_frozen_credentials.return_value = frozen
    sts = MagicMock()
    sts.assume_role.return_value = {
        "Credentials": {
            "AccessKeyId": "AK",
            "SecretAccessKey": "SK",
            "SessionToken": "ST",
            "Expiration": datetime(2030, 1, 1, tzinfo=UTC),
        }
    }
    with (
        patch("botocore.credentials.ContainerProvider.load", return_value=base),
        patch("boto3.client", return_value=sts) as client,
    ):
        out = namespace_credentials.credentials(ROLE, NS, "us-east-1")
    assert client.call_args.kwargs["aws_session_token"] == "t"
    kw = sts.assume_role.call_args.kwargs
    assert kw["RoleArn"] == ROLE
    assert kw["Tags"] == [{"Key": namespace_credentials.SESSION_TAG, "Value": NS}]
    assert out == {
        "Version": 1,
        "AccessKeyId": "AK",
        "SecretAccessKey": "SK",
        "SessionToken": "ST",
        "Expiration": "2030-01-01T00:00:00+00:00",
    }


def test_the_credential_process_ignores_its_own_profile(monkeypatch, capsys) -> None:
    monkeypatch.setenv("AWS_PROFILE", namespace_credentials.PROFILE)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent")
    seen: dict[str, str | None] = {}

    def fake(role: str, ns: str, region: str) -> dict:
        import os

        seen.update(profile=os.environ.get("AWS_PROFILE"), config=os.environ.get("AWS_CONFIG_FILE"))
        return {"Version": 1}

    with patch.object(namespace_credentials, "credentials", fake):
        assert namespace_credentials.main([ROLE, NS, "us-east-1"]) == 0
    assert seen == {"profile": None, "config": None}
    assert json.loads(capsys.readouterr().out) == {"Version": 1}


GOLD_YAML = "name: g\nquestions:\n" + "".join(
    f"  - {{id: q{i}, question: 'Q{i}?', answer: {i}, match: number, split: {'holdout' if i < 2 else 'train'}}}\n"
    for i in range(10)
)


def test_job_gold_set_keeps_the_file_split_without_a_percent() -> None:
    with patch("coa_ontology.gold_set_jobs.get_text", return_value=GOLD_YAML):
        gold = worker._job_gold_set({"gold_set_key": "k"}, "job-1")
    assert [q.id for q in gold.holdout] == ["q0", "q1"]


def test_job_gold_set_redraws_the_split_as_the_api_counted_it() -> None:
    from coa_ontology.gold_set_jobs import choose_holdout

    with patch("coa_ontology.gold_set_jobs.get_text", return_value=GOLD_YAML):
        gold = worker._job_gold_set({"gold_set_key": "k", "holdout_percent": 30}, "job-1")
    held = {q.id for q in gold.holdout}
    assert held == choose_holdout([f"q{i}" for i in range(10)], 30, seed="job-1")
    assert (len(gold.train), len(gold.holdout)) == (7, 3)
    assert {q.id for q in gold.questions} == {f"q{i}" for i in range(10)}


def test_session_rows_include_the_running_run_without_results() -> None:
    rows = worker._session_rows(
        [
            {
                "session": 1,
                "kind": "start",
                "status": "done",
                "rc": 0,
                "seconds": 90,
                "summary": "2/2 questions pass",
                "train_passed": ["q1", "q2"],
                "holdout_passed": ["h1"],
                "started_at": "2026-11-23T18:30:00+00:00",
            },
            {"session": 2, "kind": "feedback", "status": "running", "started_at": "2026-11-23T18:32:00+00:00"},
        ]
    )
    assert rows[0]["train_passed"] == 2 and rows[0]["holdout_passed"] == 1 and rows[0]["status"] == "done"
    assert rows[1] == {"session": 2, "kind": "feedback", "status": "running", "started_at": "2026-11-23T18:32:00+00:00"}


def test_job_gold_set_with_zero_holdout_trains_on_every_question() -> None:
    with patch("coa_ontology.gold_set_jobs.get_text", return_value=GOLD_YAML):
        gold = worker._job_gold_set({"gold_set_key": "k", "holdout_percent": 0}, "job-1")
    assert (len(gold.train), len(gold.holdout)) == (10, 0)


def test_resolve_dialect_asks_the_executor_for_the_one_mapped_source() -> None:
    r2rml = '<#TM> <urn:coa#datasourceId> "src-1" .'
    executor = MagicMock()

    async def resolve(namespace: str, source_id: str) -> str:
        executor.args = (namespace, source_id)
        return "postgres"

    executor.resolve_target_dialect = resolve
    with patch("coa_gold_set.executors.build_executor", return_value=executor):
        assert worker._resolve_dialect(MagicMock(), NS, r2rml) == "postgres"
    assert executor.args == (NS, "src-1")


def test_resolve_dialect_falls_back_to_athena_on_error() -> None:
    with patch("coa_gold_set.executors.build_executor", side_effect=RuntimeError("no table")):
        assert worker._resolve_dialect(MagicMock(), NS, "") == "athena"


def _entry(hid: str, **kw) -> dict:
    return {
        "hypothesis": hid,
        "session": 1,
        "at": "2026-11-24T17:00:00+00:00",
        "outcome": "kept",
        "note": "a\n  b",
        "tested": ["q1", "q2"],
        "guarded": ["q3"],
        "gained": ["q1"],
        "lost": [],
        "changed": ["Demo", "TriplesMap_Demo/POM_Age/ObjectMap", "demo_age"],
        "invalid": [],
        "train_passed_after": 4,
        **kw,
    }


def test_hypothesis_rows_trim_for_the_job_row() -> None:
    (row,) = worker._hypothesis_rows([_entry("H1", note="x" * 3000)])
    assert row["id"] == "H1" and row["session"] == 1 and row["outcome"] == "kept"
    assert row["tested"] == 2 and row["rechecked"] == 1 and row["gained"] == ["q1"]
    assert row["changed"] == ["Demo", "demo_age"] and row["changed_count"] == 3
    assert len(row["note"]) == worker.MAX_NOTE_CHARS
    assert "lost" not in row and "problems" not in row  # empty lists are left out


def test_hypothesis_feed_publishes_only_when_the_log_grows(tmp_path: Path) -> None:
    log = tmp_path / "hypotheses.jsonl"
    published: list[list[dict]] = []
    feed = worker._HypothesisFeed(log, published.append)
    feed.poll()  # no log yet
    log.write_text(json.dumps(_entry("H1")) + "\n")
    feed.poll()
    feed.poll()
    with log.open("a") as f:
        f.write(json.dumps(_entry("H2", outcome="invalid", invalid=["UNSOURCED"])) + "\n")
    feed.poll()
    assert [[r["id"] for r in rows] for rows in published] == [["H1"], ["H1", "H2"]]
    assert published[-1][1]["problems"] == ["UNSOURCED"]


def test_citable_evidence_keeps_queries_and_profiles_only() -> None:
    log = "\n".join(
        [
            json.dumps({"kind": "check", "qids": ["q1"], "text": "x"}),
            json.dumps({"kind": "sql", "id": "S1", "sql": "SELECT 1"}),
            "not json",
            json.dumps({"kind": "profile", "table": "t"}),
            json.dumps({"kind": "find", "number": 5}),
        ]
    )
    kept = [json.loads(line) for line in worker._citable_evidence(log).splitlines()]
    assert [e["kind"] for e in kept] == ["sql", "profile"]
    assert worker._citable_evidence("") == ""


def test_hypothesis_rows_carry_the_wave_scores() -> None:
    (row,) = worker._hypothesis_rows(
        [_entry("H2", wave=1, score=62, base_score=60, confirm_score=61, confirm_base_score=59, outcome="kept")]
    )
    assert (row["wave"], row["score"], row["base_score"], row["confirm_score"], row["confirm_base_score"]) == (
        1,
        62,
        60,
        61,
        59,
    )


def test_diagnostics_upload_the_transcript_where_the_api_links_it(tmp_path: Path) -> None:
    from coa_ontology import gold_set_jobs

    (tmp_path / "transcript.log").write_text("kiro-cli output", encoding="utf-8")
    jobs = MagicMock(PREFIX=gold_set_jobs.PREFIX)
    worker._upload_diagnostics(jobs, tmp_path, "ns", "p", "j")
    key, text, content_type = jobs.put_text.call_args.args
    assert key == gold_set_jobs.artifact_key("ns", "p", "j", "transcript")
    assert (text, content_type) == ("kiro-cli output", "text/plain")


def test_diagnostics_never_raise(tmp_path: Path) -> None:
    (tmp_path / "transcript.log").write_text("x", encoding="utf-8")
    jobs = MagicMock(PREFIX="gold-sets")
    jobs.put_text.side_effect = RuntimeError("s3 down")
    worker._upload_diagnostics(jobs, tmp_path, "ns", "p", "j")  # does not raise
