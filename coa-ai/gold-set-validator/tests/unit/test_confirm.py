# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path

import pytest
from coa_gold_set import confirm as cf
from coa_gold_set.gold_set import GoldSet

pytestmark = pytest.mark.unit

OLD_NS = "11111111-1111-1111-1111-111111111111"
NEW_NS = "22222222-2222-2222-2222-222222222222"
ONTO = f"<http://coa.amazon.com/namespace/{OLD_NS}/ontology/induced#> a <http://www.w3.org/2002/07/owl#Ontology> ."
R2RML = (
    "@prefix coa: <http://coa.amazon.com/vocab/coa#> .\n"
    f'<urn:m> coa:datasourceId "old-src" ; <urn:c> <http://coa.amazon.com/namespace/{OLD_NS}/ontology/induced#T> .'
)
GOLD = GoldSet.model_validate(
    {
        "name": "g",
        "questions": [
            {"id": "q1", "question": "How many?", "answer": 5, "match": "number"},
            {"id": "r1", "question": "Manual in 2019?", "match": "refusal", "split": "holdout"},
        ],
    }
)


class TestRewrite:
    def test_prefix_and_source_are_rewritten(self):
        onto, r2rml = cf.rewrite_for_namespace(ONTO, R2RML, NEW_NS, "new-src")
        assert OLD_NS not in onto + r2rml and NEW_NS in onto and NEW_NS in r2rml
        assert '"new-src"' in r2rml and "old-src" not in r2rml

    def test_two_sources_are_refused(self):
        with pytest.raises(ValueError):
            cf.rewrite_for_namespace(ONTO, R2RML + ' <urn:n> coa:datasourceId "other" .', NEW_NS, "x")


class TestAnswerFromResponse:
    def test_rows_in_key_order(self):
        a = cf.answer_from_response({"result": {"tier": 2, "resultRows": [{"n": 5}], "queryUsed": "SELECT 5"}})
        assert a.rows == [[5]] and a.columns == ["n"] and a.sql == "SELECT 5"

    def test_not_answerable_row_is_a_refusal(self):
        a = cf.answer_from_response({"result": {"resultRows": [{"answer": "NOT_ANSWERABLE_RANGE: no 2019 data"}]}})
        assert a.refused and "NOT_ANSWERABLE_RANGE" in a.error

    def test_tier3_answer_has_no_rows(self):
        a = cf.answer_from_response({"result": {"tier": 3, "synthesizedAnswer": "About five."}})
        assert a.refused and "tier 3" in a.error


class FakeClient:
    def __init__(self, fail_at: str | None = None):
        self.calls: list[str] = []
        self.fail_at = fail_at
        self.updated: dict = {}
        self.uploaded: dict[str, str] = {}

    def _maybe_fail(self, step):
        self.calls.append(step)
        if step == self.fail_at:
            raise RuntimeError(f"boom at {step}")

    def post_idempotent(self, path, body, token):
        if path == "/namespaces":
            self._maybe_fail("create_namespace")
            return {"namespace": {"namespaceId": NEW_NS}}
        if path.endswith("/sources"):
            assert body["databaseSource"]["name"], "CreateSource takes the name inside databaseSource"
            self._maybe_fail("create_source")
            return {"sourceId": "new-src"}
        self._maybe_fail("induce")
        return {"jobId": "job-1"}

    def get_source(self, ns, sid):
        return {"status": "APPROVED" if "approve" in self.calls else "PENDING_REVIEW"}

    def approve_source(self, ns, sid):
        self._maybe_fail("approve")

    def get_induction_job(self, ns, job):
        return {"status": "completed", "proposalId": "prop-1"}

    def get_proposal_upload_urls(self, ns, pid):
        return {"revisionId": "rev-1", "ontologyPutUrl": "https://s3/o", "r2rmlPutUrl": "https://s3/r"}

    def put_presigned(self, url, data, content_type, *, extra_headers=None):
        assert extra_headers == {"If-None-Match": "*"} and content_type == "text/turtle"
        self.uploaded[url] = data.decode()

    def update_proposal(self, ns, body):
        self._maybe_fail("update")
        self.updated = body

    def accept_proposal(self, ns, pid):
        self._maybe_fail("accept")

    def get_proposal(self, ns, pid):
        return {"status": "accepted"}

    def post(self, path, body):
        if "Manual" in body["query"]:
            return {"result": {"resultRows": [{"answer": "NOT_ANSWERABLE_RANGE: none"}]}}
        return {"result": {"resultRows": [{"n": 5}], "queryUsed": "SELECT 5"}}

    def update_namespace_status(self, ns, status):
        self.calls.append(f"status:{status}")

    def delete_namespace(self, ns):
        assert self.calls[-1] == "status:ARCHIVED", "a namespace must be archived before deletion"
        self.calls.append("delete_namespace")


class FakeSecrets:
    def __init__(self, value="aaaa"):
        self.value = value
        self.history: list[str] = []

    def describe_secret(self, SecretId):  # noqa: N803
        return {"Tags": [{"Key": "coa:namespace", "Value": self.value}]}

    def tag_resource(self, SecretId, Tags):  # noqa: N803
        self.value = Tags[0]["Value"]
        self.history.append(self.value)

    def untag_resource(self, SecretId, TagKeys):  # noqa: N803
        self.value = ""


def _run(tmp_path: Path, client: FakeClient, secrets: FakeSecrets) -> cf.ConfirmResult:
    token = tmp_path / "token"
    token.write_text("t")
    settings = cf.ConfirmSettings(
        api_url="https://api.example",
        token_file=token,
        owner_email="admin@example.com",
        jdbc_configuration={"engine": "POSTGRESQL", "credentialSecretArn": "arn:secret"},
    )
    c = cf.Confirmation.__new__(cf.Confirmation)
    c.s, c.gold, c.ontology, c.r2rml = settings, GOLD, ONTO, R2RML
    c.client, c.secrets, c.result, c._tag_original = client, secrets, cf.ConfirmResult(), None
    c._poll = lambda fetch, done, failed, deadline, what, interval=0: fetch()  # type: ignore[method-assign]
    return c.run()


class TestConfirmation:
    def test_happy_path_scores_and_cleans_up(self, tmp_path):
        client, secrets = FakeClient(), FakeSecrets()
        result = _run(tmp_path, client, secrets)
        assert not result.error
        assert result.passed == ["q1", "r1"]
        assert secrets.history[0] == f"aaaa {NEW_NS}" and secrets.value == "aaaa"
        assert client.calls[-1] == "delete_namespace" and result.deleted
        assert '"new-src"' in client.uploaded["https://s3/r"] and NEW_NS in client.uploaded["https://s3/o"]
        assert client.updated == {
            "proposalId": "prop-1",
            "ontologyUploaded": True,
            "r2rmlUploaded": True,
            "uploadRevisionId": "rev-1",
        }

    def test_failure_still_restores_tag_and_deletes_namespace(self, tmp_path):
        client, secrets = FakeClient(fail_at="accept"), FakeSecrets()
        result = _run(tmp_path, client, secrets)
        assert "boom at accept" in result.error and not result.results
        assert secrets.value == "aaaa"
        assert "delete_namespace" in client.calls

    def test_token_file_is_read_per_call(self, tmp_path):
        token = tmp_path / "token"
        token.write_text("one\n")
        provider = cf.FileTokenProvider(token)
        assert provider.get_id_token() == "one"
        token.write_text("two")
        assert provider.get_id_token() == "two"
