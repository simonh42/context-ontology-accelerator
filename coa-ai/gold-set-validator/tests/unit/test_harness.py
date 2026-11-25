# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import re

import pytest
from coa_gold_set import kiro
from coa_gold_set.harness import Harness

pytestmark = pytest.mark.unit


class TestDocs:
    def test_only_text_files_are_copied(self, tmp_path):
        src = tmp_path / "docs"
        (src / "sub").mkdir(parents=True)
        (src / "t01.md").write_text("# t01")
        (src / "sub" / "notes.txt").write_text("x")
        (src / "data.xpt").write_bytes(b"\0")
        (src / "link.md").symlink_to(src / "t01.md")
        h = Harness.__new__(Harness)
        h.docs_dir, h.workspace, h.harness_dir = src, tmp_path / "ws", tmp_path / "harness"
        h.workspace.mkdir()
        assert h._copy_docs() == 2
        for root in (h.workspace, h.harness_dir):
            # The harness keeps its own copy, which citations are checked against.
            assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*.*")) == [
                "docs/sub/notes.txt",
                "docs/t01.md",
            ]

    def test_no_docs(self, tmp_path):
        h = Harness.__new__(Harness)
        h.docs_dir, h.workspace = None, tmp_path
        assert h._copy_docs() == 0


class TestAgentSandbox:
    def test_only_the_checker_is_allowed(self, tmp_path):
        cmd = kiro.checker_command("/venv/bin/python")
        config = kiro.agent_config(tmp_path, cmd, "rules")
        allowed = config["toolsSettings"]["execute_bash"]["allowedCommands"][0]
        assert config["toolsSettings"]["execute_bash"]["denyByDefault"] is True
        assert re.match(allowed, f"{cmd} check")
        assert re.match(allowed, f"{cmd} check q1 q-2")
        for bad in (f"{cmd} check | grep x", f"{cmd} check; rm x", f"{cmd} check $(id)", "aws sts get-caller-identity"):
            assert not re.match(allowed, bad)
        assert config["toolsSettings"]["fs_write"]["allowedPaths"] == [str(tmp_path), f"{tmp_path}/**"]

    def test_v2_engine_and_no_interactive(self):
        argv = kiro.kiro_command("go", resume=True, model=None)
        assert argv[1:4] == ["--v2", "chat", "--no-interactive"] and argv[-2:] == ["--resume", "go"]


class TestSessionRows:
    """A row per kiro-cli run: reported when it starts, completed when it has been checked."""

    def _harness(self, tmp_path, verdicts):
        from types import SimpleNamespace

        from coa_gold_set.harness import Budget, Verdict

        h = Harness.__new__(Harness)
        h.budget = Budget(max_sessions=3, total_seconds=3600)
        h.out = tmp_path
        h.harness_dir = tmp_path / "harness"
        h.workspace = tmp_path / "ws"
        h.harness_dir.mkdir()
        h.workspace.mkdir()
        (h.workspace / "ontology.ttl").write_text("o")
        (h.workspace / "r2rml.ttl").write_text("r")
        from coa_gold_set import hypotheses

        hypotheses.init_accepted(h.harness_dir, "o", "r", {})
        h.kiro_model = None
        h.gold = SimpleNamespace(train=["q1", "q2"], holdout=["h1"])
        ok = SimpleNamespace(parse_error=None)
        queue = [Verdict(ok, t, hd, [], []) for t, hd in verdicts]
        h.before = Verdict(ok, [], [], [], [])
        h.verify = lambda onto, r2rml: queue.pop(0)
        h._train_report = lambda *a: "report"
        self.snapshots = []
        h.on_progress = lambda snap: self.snapshots.append((snap["phase"], [dict(s) for s in snap["sessions"]]))
        return h

    def test_rows_appear_at_start_and_end_with_status(self, tmp_path, monkeypatch):
        h = self._harness(tmp_path, [(["q1"], []), (["q1", "q2"], ["h1"])])
        rcs = iter([kiro.STALLED_RC, 0])
        seen_at_start = []

        def run_session(*args, **kwargs):
            # The row for this run is already reported, as running, when kiro-cli starts.
            seen_at_start.append((kwargs["resume"], self.snapshots[-1][1][-1]["status"]))
            # Each run keeps a hypothesis, so the kept state changes.
            from coa_gold_set import hypotheses

            hypotheses.keep(h.harness_dir, f"o{len(seen_at_start)}", "r", {})
            return next(rcs)

        monkeypatch.setattr(kiro, "run_session", run_session)
        best, sessions = h._agent_loop((h.before, "o", "r"), n_train=2)

        assert seen_at_start == [(False, "running"), (True, "running")]
        assert [(s["session"], s["kind"], s["status"], s["rc"]) for s in sessions] == [
            (1, "start", "stalled", kiro.STALLED_RC),
            (2, "nudge", "done", 0),
        ]
        assert sessions[1]["train_passed"] == ["q1", "q2"] and "started_at" in sessions[1]
        phases = [p for p, _ in self.snapshots]
        assert phases.count("checking the agent's changes") == 2
        assert best[0].train_passed == ["q1", "q2"]

    def test_a_failed_exit_and_a_feedback_resume(self, tmp_path, monkeypatch):
        h = self._harness(tmp_path, [([], []), (["q1", "q2"], [])])
        rcs = iter([1, 0])
        monkeypatch.setattr(kiro, "run_session", lambda *a, **k: next(rcs))
        _, sessions = h._agent_loop((h.before, "o", "r"), n_train=2)
        assert [(s["kind"], s["status"]) for s in sessions] == [("start", "failed"), ("feedback", "done")]
