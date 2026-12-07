"""Several proposals can be pending in a namespace, but they are accepted one at a time
and only while still based on the ontology as it stands.

``accept_proposal`` refuses (409) when another proposal is mid-accept or has a failed
accept, when a proposal that touches the same content was accepted after this one was
created, and when two accepts race.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_ontology import proposals
from fastapi import HTTPException

NS = "ns-1"
EARLIER = "2026-12-01T10:00:00+00:00"
MIDDLE = "2026-12-02T10:00:00+00:00"
LATER = "2026-12-03T10:00:00+00:00"


def _proposal(pid, status="pending", created=EARLIER, updated=None, ds=("ds-a",), source_type="STRUCTURED"):
    return {
        "proposal_id": pid,
        "status": status,
        "created_at": created,
        "updated_at": updated or created,
        "source_type": source_type,
        "job_id": pid,
        "ontology_id": "https://example.com/ont#",
        "ontology_turtle": "@prefix ex: <https://example.com/ont#> .",
        "metadata": {"datasource_ids": list(ds), "label": "run"},
    }


def _store(*rows):
    """A dynamo_store stand-in whose list_proposals filters ``rows`` by status."""
    store = MagicMock()
    store.get_proposal_by_id.side_effect = lambda pid, namespace: next(
        (r for r in rows if r["proposal_id"] == pid), None
    )
    store.get_reviewed_proposal.return_value = None
    store.list_proposals.side_effect = lambda namespace=None, status=None, limit=50, **kw: [
        r for r in rows if r["status"] == status
    ]
    return store


def _accept(store, pid):
    # An explicit ontology_id skips the one-induced-ontology-per-namespace lookup.
    body = proposals.AcceptProposalRequest(ontology_id="https://example.com/ont#")
    with patch.object(proposals, "dynamo_store", store), patch.object(proposals, "Thread") as thread:
        out = proposals.accept_proposal(pid, body, namespace=NS)
    return out, thread


class TestTouchSameContent:
    def test_overlapping_sources_conflict(self):
        assert proposals._touch_same_content(_proposal("a", ds=("s1", "s2")), _proposal("b", ds=("s2",)))

    def test_disjoint_sources_do_not_conflict(self):
        assert not proposals._touch_same_content(_proposal("a", ds=("s1",)), _proposal("b", ds=("s2",)))

    def test_proposal_without_sources_conflicts_with_every_table_proposal(self):
        # A bridge run names no sources: it works on the whole ontology.
        bridge = _proposal("bridge", ds=(), source_type="BRIDGE")
        assert proposals._touch_same_content(bridge, _proposal("b", ds=("s2",)))

    def test_document_and_table_proposals_never_conflict(self):
        doc = _proposal("doc", ds=(), source_type="UNSTRUCTURED")
        assert not proposals._touch_same_content(doc, _proposal("b", ds=("s2",)))
        assert not proposals._touch_same_content(doc, _proposal("bridge", ds=(), source_type="BRIDGE"))

    def test_two_document_proposals_conflict(self):
        assert proposals._touch_same_content(
            _proposal("d1", ds=(), source_type="UNSTRUCTURED"), _proposal("d2", ds=(), source_type="UNSTRUCTURED")
        )


class TestAcceptOneAtATime:
    def test_accepts_when_nothing_else_is_going_on(self):
        store = _store(_proposal("p1"), _proposal("p2", ds=("ds-b",)))
        out, thread = _accept(store, "p1")
        assert out.status == "accepting"
        thread.return_value.start.assert_called_once()

    @pytest.mark.parametrize("other_status", ["accepting", "embeddings_sync", "accept_failed"])
    def test_refuses_while_another_proposal_is_mid_accept_or_failed(self, other_status):
        store = _store(_proposal("p1"), _proposal("p2", status=other_status, ds=("ds-b",)))
        with pytest.raises(HTTPException) as exc:
            _accept(store, "p1")
        assert exc.value.status_code == 409
        assert "'p2'" in exc.value.detail
        store.update_proposal.assert_not_called()

    def test_a_failed_accept_of_the_same_proposal_can_be_retried(self):
        store = _store(_proposal("p1", status="accept_failed"))
        out, _ = _accept(store, "p1")
        assert out.status == "accepting"

    def test_refuses_a_proposal_made_stale_by_an_accept_from_the_same_sources(self):
        # p1 was created at EARLIER; p2 (same source) was accepted at LATER.
        store = _store(
            _proposal("p1", created=EARLIER), _proposal("p2", status="accepted", created=MIDDLE, updated=LATER)
        )
        with pytest.raises(HTTPException) as exc:
            _accept(store, "p1")
        assert exc.value.status_code == 409
        assert "'p2'" in exc.value.detail
        assert "new induction" in exc.value.detail
        store.update_proposal.assert_not_called()

    def test_an_accept_from_other_sources_does_not_make_it_stale(self):
        store = _store(
            _proposal("p1", created=EARLIER, ds=("ds-a",)),
            _proposal("p2", status="accepted", created=MIDDLE, updated=LATER, ds=("ds-b",)),
        )
        out, _ = _accept(store, "p1")
        assert out.status == "accepting"

    def test_an_accept_from_before_the_proposal_was_created_does_not_make_it_stale(self):
        store = _store(
            _proposal("p2", status="accepted", created=EARLIER, updated=MIDDLE),
            _proposal("p1", created=LATER),
        )
        out, _ = _accept(store, "p1")
        assert out.status == "accepting"

    def test_two_accepts_that_race_both_back_out(self):
        p1, p2 = _proposal("p1"), _proposal("p2", ds=("ds-b",))
        store = _store(p1, p2)

        # After p1 flips to accepting, p2 is seen accepting too.
        def flip(pid, namespace, status=None, **kw):
            row = {"p1": p1, "p2": p2}[pid]
            if status == "accepting" and kw.get("expected_status") != "accepting":
                row["status"] = "accepting"
                p2["status"] = "accepting"  # the other request got there at the same moment
            elif status:
                row["status"] = status

        store.update_proposal.side_effect = flip
        with pytest.raises(HTTPException) as exc:
            _accept(store, "p1")
        assert exc.value.status_code == 409
        assert "same time" in exc.value.detail
        # p1 was put back to what it was, so the user can simply retry.
        restore = store.update_proposal.call_args_list[-1]
        assert restore.args == ("p1",)
        assert restore.kwargs["status"] == "pending"
        assert restore.kwargs["expected_status"] == "accepting"

    def test_an_already_accepted_proposal_is_idempotent_even_with_others_busy(self):
        store = _store(_proposal("p1", status="accepted"), _proposal("p2", status="accepting"))
        out, thread = _accept(store, "p1")
        assert out.status == "accepted"
        thread.assert_not_called()
