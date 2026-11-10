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
    session_id: str | None = None

    async def _one(prompt: str, resume: str | None, *, watch_deadline: bool) -> str:
        nonlocal session_id
        chunks: list[str] = []
        kwargs = {"resume": resume} if resume else {}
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
            **kwargs,
        )
        async for message in query(prompt=prompt, options=options):
            if watch_deadline and deadline is not None and time.time() > deadline:
                raise TimeoutError(f"killed after {common.fmt_dur(args.timeout)}")
            if common.stop_event.is_set():
                break
            blocks = []
            for block in getattr(message, "content", []) or []:
                item = {"block": type(block).__name__}
                for key in ("text", "name", "id", "input", "content", "is_error"):
                    if hasattr(block, key):
                        item[key] = common.jsonable(getattr(block, key))
                blocks.append(item)
            common.append_trajectory(traj_path, {
                "kind": type(message).__name__,
                "blocks": blocks,
                "result": common.jsonable(getattr(message, "result", None)),
            })
            if isinstance(message, AssistantMessage):
                for block in getattr(message, "content", []) or []:
                    if isinstance(block, TextBlock):
                        chunks.append(block.text)
                        board.update(spec.key, tail=block.text)
                    name = getattr(block, "name", None)
                    if name:
                        board.update(spec.key, phase="repair", tool=str(name))
            elif isinstance(message, ResultMessage):
                session_id = getattr(message, "session_id", None) or session_id
                if getattr(message, "result", None):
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

    return asyncio.run(_go())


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
