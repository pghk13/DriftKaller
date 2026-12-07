#!/usr/bin/env python3
"""Run DriftKaller 3-module PoC migration using the Claude Code SDK (`claude_agent_sdk`).

Checks out each bug's downstream tree (`dataset/checkout.sh`), then runs Module 1
(Configuration Options Adaptation), Module 2 (QEMU Settings Adaptation), and
Module 3 (Iterative Runtime State Driven PoC Migration) within `--timeout`
seconds (default 90 minutes).

  python3 run_repair_claude.py dataset/dataset.json --distro ubuntu --jobs 2 --skip success --dry-run
"""
from __future__ import annotations

import argparse
from pathlib import Path

import repair_agents_common as common


def run_one(
    index: int,
    spec: common.Spec,
    args: argparse.Namespace,
    board: common.LiveBoard,
    logs: Path,
) -> common.BugResult:
    return common.run_driftkaller_one(index, spec, args, board, logs, backend="claude")


def main(argv: list[str] | None = None) -> int:
    return common.run_batch(
        "DriftKaller (Claude Code SDK)",
        argv,
        run_one,
        default_backend="claude",
    )


if __name__ == "__main__":
    raise SystemExit(main())
