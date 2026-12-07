#!/usr/bin/env python3
"""Primary CLI entry point for DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels.

Executes the three-module multi-agent pipeline (Paper Sec. 4):
  - Module 1: Configuration Options Adaptation (`module1/`)
  - Module 2: QEMU Settings Adaptation (`module2/`)
  - Module 3: Iterative Runtime State Driven PoC Migration (`module3/`)

Examples:
  python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --jobs 5 --skip success
  python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --bug-id 03d7b43290037d1f87ca --dry-run
  python3 run_driftkaller.py dataset/dataset.json --distro fedora --no-m1   # Ablation w/o M1
"""
from __future__ import annotations

import repair_agents_common as common


def main(argv: list[str] | None = None) -> int:
    return common.run_batch(
        "DriftKaller multi-agent PoC migration",
        argv,
        allow_backend_flag=True,
        default_backend="claude",
    )


if __name__ == "__main__":
    raise SystemExit(main())
