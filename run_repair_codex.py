#!/usr/bin/env python3
"""Run Module 2 repair with one Codex agent per bug.

Checks out the tree, then gives the agent --timeout seconds (default 90 minutes)
to compile, boot, and repair. No max_turns cap.

  python3 run_repair_codex.py dataset/dataset.json --distro ubuntu --jobs 2 --skip success --dry-run
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

import repair_agents_common as common


def run_one(
    index: int,
    spec: common.Spec,
    args: argparse.Namespace,
    board: common.LiveBoard,
    logs: Path,
) -> common.BugResult:
    log_path = logs / f"{spec.bug_id}.codex.log"

    def drive(traj_path: Path, started: float) -> tuple[str, bool]:
        from openai_codex import ApprovalMode, Codex, Sandbox

        texts: list[str] = []
        deadline = common.agent_deadline(started, args.timeout)
        thread_id = ""
        try:
            with Codex() as codex:
                thread = codex.thread_start(
                    approval_mode=ApprovalMode.deny_all,
                    sandbox=Sandbox.full_access,
                    cwd=str(common.ROOT),
                    model=args.model or None,
                    developer_instructions=common.AGENT_RULES,
                )
                thread_id = thread.id
                text, timed_out = _run_until_deadline(
                    thread, common.build_prompt(spec, args.timeout), spec, board, deadline
                )
                texts.append(text)
                if timed_out and common.should_close_ledger(spec):
                    board.update(spec.key, phase="ledger")
                    closer = thread.run(common.closing_prompt(spec, args.timeout))
                    closing = getattr(closer, "final_response", "") or ""
                    texts.append(closing)
        finally:
            if thread_id:
                common.copy_trajectory(_rollout_file(thread_id), traj_path)
        common.write_prose_log(log_path, "\n\n".join(part for part in texts if part))
        return (texts[-1] if texts else ""), True

    return common.run_one_agent(index, spec, args, board, logs, "codex", drive)


def _rollout_file(thread_id: str) -> Path | None:
    """Codex app-server session: ~/.codex/sessions/YYYY/MM/DD/rollout-*-<thread-id>.jsonl."""
    matches = sorted((Path.home() / ".codex" / "sessions").glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
    return matches[-1] if matches else None


def _turn_failure(event) -> str:
    """Empty unless this event is a failed turn/completed."""
    if getattr(event, "method", "") != "turn/completed":
        return ""
    turn = getattr(getattr(event, "payload", None), "turn", None)
    err = getattr(turn, "error", None)
    if err is None:
        return ""
    return getattr(err, "message", None) or "turn failed"


def _retriable(message: str) -> bool:
    text = message.lower()
    return any(
        phrase in text
        for phrase in (
            "stream disconnected",
            "stream closed",
            "rate limit",
            "connection",
            "timed out",
            "timeout",
            "overloaded",
            "server error",
        )
    )


def _pause(seconds: float, deadline: float | None) -> bool:
    """Sleep, but wake for the deadline or a stop request. True if time ran out."""
    end = time.time() + seconds
    while time.time() < end:
        if common.stop_event.is_set():
            return False
        if deadline is not None and time.time() >= deadline:
            return True
        time.sleep(min(1.0, end - time.time()))
    return deadline is not None and time.time() >= deadline


def _run_until_deadline(thread, prompt: str, spec, board, deadline: float | None) -> tuple[str, bool]:
    """Stream Codex turns until the repair finishes or the clock runs out.

    Dashscope closes the response stream under load. That used to end the bug.
    A dropped or rate-limited turn is resumed on the same thread.
    """
    prompt_now = prompt
    timed_out = False
    chunks: list[str] = []
    delay = 5.0
    while True:
        if common.stop_event.is_set():
            break
        if deadline is not None and time.time() > deadline:
            timed_out = True
            break
        turn = thread.turn(prompt_now)
        failure = ""
        for event in turn.stream():
            if deadline is not None and time.time() > deadline:
                turn.interrupt()
                timed_out = True
                break
            if common.stop_event.is_set():
                turn.interrupt()
                break
            kind = ""
            payload = getattr(event, "payload", None)
            item = getattr(payload, "item", None)
            if getattr(event, "method", "") == "item/started":
                kind = str(getattr(item, "type", "") or "")
                if kind:
                    board.update(spec.key, phase="repair", tool=kind)
            delta = getattr(payload, "delta", None)
            if isinstance(delta, str) and delta:
                chunks.append(delta)
                board.update(spec.key, tail="".join(chunks))
            failure = _turn_failure(event) or failure
        if timed_out or common.stop_event.is_set() or not failure or not _retriable(failure):
            if failure and not timed_out:
                chunks.append(f"\n[orchestrator] {failure}\n")
            break
        chunks.append(f"\n[orchestrator] {failure}; resuming\n")
        board.update(spec.key, phase="retry", tail=failure)
        if _pause(delay, deadline):
            timed_out = True
            break
        delay = min(delay * 2, 60.0)
        prompt_now = (
            "The previous turn was cut off by the API before it finished: "
            f"{failure}. Continue the same repair from where you stopped. "
            "Do not repeat a step that already succeeded. "
            "Do not kill any process you did not start."
        )
    return "".join(chunks), timed_out


def main(argv: list[str] | None = None) -> int:
    return common.run_batch(
        "Codex repair agents",
        argv,
        run_one,
    )


if __name__ == "__main__":
    raise SystemExit(main())
