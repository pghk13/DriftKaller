#!/usr/bin/env python3
"""Run Module 2 repair with one Claude Code agent per bug.

Checks out the tree, then gives the agent --timeout seconds (default 2 hours)
to compile, boot, and repair. No max_turns cap.

  python3 run_repair_claude.py dataset/dataset.json --distro ubuntu --jobs 2 --skip success --dry-run
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

import repair_agents_common as common


def _consume(
    spec: common.Spec,
    args: argparse.Namespace,
    board: common.LiveBoard,
    log_path: Path,
    started: float,
) -> str:
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

    deadline = None if args.timeout <= 0 else started + args.timeout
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
            **kwargs,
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
        if timed_out and common.ledger_success(spec) != "TRUE" and not common.stop_event.is_set():
            board.update(spec.key, phase="ledger")
            parts.append(await _one(common.closing_prompt(spec, args.timeout), session_id, watch_deadline=False))
        body = "\n".join(parts)
        log_path.write_text(body, encoding="utf-8")
        return body

    return asyncio.run(_go())


def run_one(
    index: int,
    spec: common.Spec,
    args: argparse.Namespace,
    board: common.LiveBoard,
    logs: Path,
) -> common.BugResult:
    prep_started = time.time()
    try:
        common.prepare_and_check(spec, args, board, index)
    except InterruptedError:
        result = common.BugResult(spec, "interrupted", time.time() - prep_started, "stopped before agent")
        board.finish_bug(result)
        return result
    except Exception as exc:  # noqa: BLE001
        result = common.BugResult(spec, "error", time.time() - prep_started, common.clip(str(exc), 200))
        board.finish_bug(result)
        return result
    if common.stop_event.is_set():
        result = common.BugResult(spec, "interrupted", time.time() - prep_started, "stopped before agent")
        board.finish_bug(result)
        return result
    started = time.time()

    log_path = logs / f"{spec.bug_id}.claude.log"
    note = ""
    ok_process = False
    try:
        text = _consume(spec, args, board, log_path, started)
        note = common.clip(text, 160)
        ok_process = True
    except ImportError as exc:
        note = f"claude-agent-sdk is not installed ({exc})"
    except Exception as exc:  # noqa: BLE001
        note = common.clip(str(exc), 200)
    return common.finish_from_ledger(spec, started, board, note, ok_process)


def main(argv: list[str] | None = None) -> int:
    return common.run_batch("Claude Code repair agents", argv, run_one)


if __name__ == "__main__":
    raise SystemExit(main())
