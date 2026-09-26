#!/usr/bin/env python3
"""Run Module 2 repair with one Codex agent per bug.

Checks out the tree, then gives the agent --timeout seconds (default 2 hours)
to compile, boot, and repair. No max_turns cap.

  python3 run_repair_codex.py dataset/dataset.json --distro ubuntu --jobs 2 --skip success --dry-run
"""
from __future__ import annotations

import argparse
import sys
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

    log_path = logs / f"{spec.bug_id}.codex.log"
    texts: list[str] = []
    note = ""
    ok_process = False
    try:
        from openai_codex import ApprovalMode, Codex, Sandbox
    except ImportError as exc:
        result = common.BugResult(spec, "error", time.time() - started, f"openai-codex is not installed ({exc})")
        board.finish_bug(result)
        return result

    deadline = None if args.timeout <= 0 else started + args.timeout
    try:
        with Codex() as codex:
            thread = codex.thread_start(
                approval_mode=ApprovalMode.deny_all,
                sandbox=Sandbox.full_access,
                cwd=str(common.ROOT),
                model=args.model or None,
            )
            text, timed_out = _run_until_deadline(
                thread, common.build_prompt(spec, args.timeout), spec, board, deadline
            )
            texts.append(text)
            if timed_out and common.ledger_success(spec) != "TRUE" and not common.stop_event.is_set():
                board.update(spec.key, phase="ledger")
                closer = thread.run(common.closing_prompt(spec, args.timeout))
                texts.append(getattr(closer, "final_response", "") or "")
        log_path.write_text("\n\n".join(texts), encoding="utf-8")
        note = common.clip(texts[-1] if texts else "", 160)
        ok_process = True
    except Exception as exc:  # noqa: BLE001
        note = common.clip(str(exc), 200)
        ok_process = False
    return common.finish_from_ledger(spec, started, board, note, ok_process)


def _run_until_deadline(thread, prompt: str, spec, board, deadline: float | None) -> tuple[str, bool]:
    """Stream one Codex turn until it finishes or the repair clock runs out."""
    turn = thread.turn(prompt)
    timed_out = False
    chunks: list[str] = []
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
    return "".join(chunks), timed_out


def main(argv: list[str] | None = None) -> int:
    return common.run_batch(
        "Codex repair agents",
        argv,
        run_one,
    )


if __name__ == "__main__":
    raise SystemExit(main())
