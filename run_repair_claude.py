#!/usr/bin/env python3
"""Run Module 2 repair with one Claude Code agent per bug.

Checks out the tree, then gives the agent --timeout seconds (default 90 minutes)
to compile, boot, and repair. No max_turns cap.

  python3 run_repair_claude.py dataset/dataset.json --distro ubuntu --jobs 2 --skip success --dry-run
"""
from __future__ import annotations

import argparse
import asyncio
import time
import uuid
from pathlib import Path

import repair_agents_common as common


def _consume(
    spec: common.Spec,
    args: argparse.Namespace,
    board: common.LiveBoard,
    log_path: Path,
    traj_path: Path,
    started: float,
) -> str:
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

    deadline = common.agent_deadline(started, args.timeout)
    session_id = str(uuid.uuid4())
    session_path = _session_file(session_id)

    async def _one(prompt: str, resume: str | None, *, watch_deadline: bool) -> str:
        chunks: list[str] = []
        options = ClaudeAgentOptions(
            cwd=common.ROOT,
            permission_mode="bypassPermissions",
            allowed_tools=["Read", "Write", "Edit", "Bash", "Glob", "Grep"],
            model=args.model or None,
            max_turns=None,
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": common.AGENT_RULES,
            },
            resume=resume,
            session_id=None if resume else session_id,
        )
        async for message in query(prompt=prompt, options=options):
            if watch_deadline and deadline is not None and time.time() > deadline:
                raise TimeoutError(f"killed after {common.fmt_dur(args.timeout)}")
            if common.stop_event.is_set():
                break
            if isinstance(message, AssistantMessage):
                for block in getattr(message, "content", []) or []:
                    if isinstance(block, TextBlock):
                        chunks.append(block.text)
                        board.update(spec.key, tail=block.text)
                    name = getattr(block, "name", None)
                    if name:
                        board.update(spec.key, phase="repair", tool=str(name))
            elif isinstance(message, ResultMessage) and getattr(message, "result", None):
                chunks.append(str(message.result))
        return "\n".join(chunks)

    async def _go() -> str:
        parts: list[str] = []
        timed_out = False
        try:
            parts.append(await _one(common.build_prompt(spec, args.timeout), None, watch_deadline=True))
        except TimeoutError:
            timed_out = True
        if timed_out and common.should_close_ledger(spec):
            board.update(spec.key, phase="ledger")
            parts.append(await _one(common.closing_prompt(spec, args.timeout), session_id, watch_deadline=False))
        body = "\n".join(parts)
        common.write_prose_log(log_path, body)
        return body

    try:
        return asyncio.run(_go())
    finally:
        common.copy_trajectory(Path(session_path), traj_path)


def _session_file(session_id: str) -> str:
    """Official Claude Code transcript: ~/.claude/projects/<cwd>/<session-id>.jsonl.

    The directory name is the cwd with every non-alphanumeric character
    replaced by a hyphen, which is how the CLI names project folders.
    """
    import os
    import re
    import unicodedata

    config = os.environ.get("CLAUDE_CONFIG_DIR")
    home = Path(config) if config else Path.home() / ".claude"
    cwd = unicodedata.normalize("NFC", os.path.realpath(common.ROOT))
    name = re.sub(r"[^a-zA-Z0-9]", "-", cwd)
    return str(home / "projects" / name / f"{session_id}.jsonl")


def run_one(
    index: int,
    spec: common.Spec,
    args: argparse.Namespace,
    board: common.LiveBoard,
    logs: Path,
) -> common.BugResult:
    log_path = logs / f"{spec.bug_id}.claude.log"

    def drive(traj_path: Path, started: float) -> tuple[str, bool]:
        return _consume(spec, args, board, log_path, traj_path, started), True

    return common.run_one_agent(index, spec, args, board, logs, "claude", drive)


def main(argv: list[str] | None = None) -> int:
    return common.run_batch("Claude Code repair agents", argv, run_one)


if __name__ == "__main__":
    raise SystemExit(main())
