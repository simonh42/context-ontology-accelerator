# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run one sandboxed kiro-cli agent session in a workspace.

Modelled on ``kiro_formalizer.py`` in the provably-correct chatbot sample. The
agent is workspace-local and nothing is blanket-trusted: file reads and writes are
auto-allowed only inside the workspace, and the only command it may run is the
checker's check, profile, find, sql, propose and wave subcommands (anchored
regexes). Anything else needs an approval that
``--no-interactive`` cannot give, so it is refused.

kiro-cli authenticates with ``KIRO_API_KEY`` when set, otherwise with the login the
host already has.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

AGENT_NAME = "gold-set-fixer"
TIMED_OUT_RC = -9
STALLED_RC = -14


def checker_command(python: str) -> str:
    """What the agent types to run the checker."""
    return f"{python} -m coa_gold_set.checker"


def agent_config(workspace: Path, checker_cmd: str, rules: str) -> dict:
    """The workspace-local agent definition."""
    ws = workspace.resolve()
    checker_re = f"^{re.escape(checker_cmd)} check( [A-Za-z0-9_-]{{1,64}}){{0,50}}$"
    profile_re = f"^{re.escape(checker_cmd)} profile [A-Za-z0-9_]{{1,128}}( [A-Za-z0-9_]{{1,128}}){{0,60}}$"
    find_re = f"^{re.escape(checker_cmd)} find -?[0-9][0-9,]{{0,20}}(\\.[0-9]{{1,10}})?( [A-Za-z0-9_]{{1,128}})?$"
    propose_re = f"^{re.escape(checker_cmd)} propose$"
    wave_re = f"^{re.escape(checker_cmd)} wave$"
    sql_re = f"^{re.escape(checker_cmd)} sql$"
    return {
        "name": AGENT_NAME,
        "description": "Fixes an ontology until the gold-set questions are answered correctly",
        "prompt": rules,
        "tools": ["fs_read", "fs_write", "execute_bash"],
        "allowedTools": [],
        "toolsSettings": {
            "execute_bash": {
                "allowedCommands": [checker_re, profile_re, find_re, sql_re, propose_re, wave_re],
                "denyByDefault": True,
            },
            "fs_read": {"allowedPaths": [str(ws), f"{ws}/**"]},
            "fs_write": {"allowedPaths": [str(ws), f"{ws}/**"]},
        },
        "mcpServers": {},
        "includeMcpJson": False,
        "resources": [],
    }


def write_agent(workspace: Path, checker_cmd: str, rules: str) -> None:
    """Write ``.kiro/agents/<name>.json`` into the workspace."""
    agents = workspace / ".kiro" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / f"{AGENT_NAME}.json").write_text(json.dumps(agent_config(workspace, checker_cmd, rules), indent=2))


def kiro_command(message: str, *, resume: bool, model: str | None) -> list[str]:
    """The kiro-cli argv for one session (or a resume of it)."""
    # --v2: the agent's sandbox is a V2 ``toolsSettings`` allowlist (the checker
    # command, workspace paths). kiro-cli 3.5's default V3 engine drops an
    # allowlisted shell tool rather than honouring the list, which leaves the
    # agent unable to run the checker.
    cmd = [
        os.environ.get("KIRO_CLI_PATH", "kiro-cli"),
        "--v2",
        "chat",
        "--no-interactive",
        "--agent",
        AGENT_NAME,
        "--output-format",
        "stream-json",
    ]
    if model:
        cmd += ["--model", model]
    if resume:
        cmd.append("--resume")
    cmd.append(message)
    return cmd


def _transcript_line(line: str) -> str | None:
    """A readable line for one stream-json event, or None to skip it."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return line.rstrip("\n")
    data = event.get("data") if isinstance(event, dict) else None
    update = (data or {}).get("update") if isinstance(data, dict) else None
    if not isinstance(update, dict):
        return None
    kind = update.get("sessionUpdate")
    if kind == "agent_message_chunk":
        content = update.get("content") or {}
        return content.get("text") if isinstance(content, dict) else None
    if kind == "tool_call":
        return f"\n[tool] {update.get('title') or update.get('kind') or ''}\n"
    return None


def metered_credits(line: str) -> float:
    """The credits kiro-cli metered in one stream-json event (0 when it carries none)."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return 0.0
    data = event.get("data") if isinstance(event, dict) and event.get("type") == "metadata" else None
    usage = data.get("meteringUsage") if isinstance(data, dict) else None
    if not isinstance(usage, list):
        return 0.0
    return sum(
        float(u["value"])
        for u in usage
        if isinstance(u, dict) and u.get("unit") == "credit" and isinstance(u.get("value"), int | float)
    )


def run_session(
    workspace: Path,
    message: str,
    *,
    resume: bool,
    timeout: float,
    idle_timeout: float,
    transcript: Path,
    env: dict[str, str],
    model: str | None = None,
    credits: list[float] | None = None,
) -> int:
    """Run kiro-cli until it exits, times out or goes silent; returns its exit code.

    When ``credits`` is given, the credits kiro-cli meters are added to its single item.
    """
    if credits is not None and not credits:
        credits.append(0.0)
    cmd = kiro_command(message, resume=resume, model=model)
    last_output = [time.monotonic()]
    with transcript.open("a", encoding="utf-8") as log:
        log.write(f"\n===== session {'resume' if resume else 'start'} {time.strftime('%H:%M:%S')} =====\n")
        # argv list, no shell: the message is one argument.
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            cwd=workspace,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )

        def pump() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                last_output[0] = time.monotonic()
                if credits is not None:
                    credits[0] += metered_credits(line)
                text = _transcript_line(line)
                if text:
                    log.write(text)
                    log.flush()

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        rc: int | None = None
        while rc is None:
            try:
                rc = proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                if now > deadline:
                    _kill(proc)
                    rc = TIMED_OUT_RC
                elif now - last_output[0] > idle_timeout:
                    _kill(proc)
                    rc = STALLED_RC
        reader.join(timeout=5)
        log.write(f"\n===== session ended rc={rc} =====\n")
    return rc


def _kill(proc: subprocess.Popen) -> None:
    """Kill kiro-cli and everything it started (it leads its own session)."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)
