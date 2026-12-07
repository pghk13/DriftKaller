#!/usr/bin/env python3
"""Module 3: Iterative Runtime State Driven PoC Migration Loop (Paper Sec. 4.4, Fig. 2, Fig. 9, Fig. 10).

Coordinates the full iterative runtime-state-driven migration loop and cross-module
feedback back to Module 1 (Configuration Options Adaptation) and Module 2 (QEMU
Settings Adaptation):

  1. Replays candidate PoC p_0 (initially upstream `repro.c`) on the downstream
     Ready QEMU Environment prepared by Module 1 + Module 2 (with ftrace enabled).
     If the target KASAN crash (`report.reference`) is already reproduced, stops
     immediately and archives the Downstream Vulnerability Report (`TRUE`).
  2. If `--no-m3` (ablation w/o M3) is enabled, terminates after step 1 without
     iterative divergence localization, runtime state diagnosis, or PoC repair.
  3. Otherwise repeats until triggered or the 90-minute time budget expires:
       (a) Replay Path Comparison & Divergence Identification (`divergence_agent.py`)
           -> DivR^up, DivR^down_i
       (b) Runtime State Diagnosis (`instrumentation.py` + `diagnosis_agent.py`)
           -> printk probes -> S^up, S^down_i -> DiagR = (Delta, E, G)
       (c) PoC Repair and Replay (`poc_repair_agent.py`)
           -> p_{i+1} (`poc_modified.v{i+1}.c`)
       (d) Cross-Module Feedback Check (Paper Fig. 2 & Sec. 4.4):
           Runs Module 1 Online PoC Requirement Inference on p_{i+1}. If C_poc(p_{i+1})
           requires additional configuration options not yet `=y` in downstream `.config`,
           rebuilds the downstream kernel via Module 1 and re-validates QEMU boot via
           Module 2 (reusing the previously validated QEMU settings).
       (e) Replays p_{i+1} on the downstream QEMU guest (with ftrace enabled) and checks
           for matching KASAN vulnerability reproduction.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

TOOLS_DIR = Path(__file__).resolve().parent
MODULE3_ROOT = TOOLS_DIR.parent
REPO_ROOT = MODULE3_ROOT.parent

sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "module1" / "tools"))
sys.path.insert(0, str(REPO_ROOT / "module2" / "tools"))
sys.path.insert(0, str(TOOLS_DIR))

from llm_agent import AgentConfig, deadline_exceeded  # noqa: E402
import compile as m1_compile  # noqa: E402
from poc_inference import infer_poc_requirements  # noqa: E402
import qemu_adapter as m2_adapter  # noqa: E402
from crash_matcher import verify_crash_reproduction  # noqa: E402
from diagnosis_agent import run_runtime_state_diagnosis  # noqa: E402
from divergence_agent import extract_divergence_records  # noqa: E402
from ftrace_runner import fallback_upstream_trace_from_assets, replay_poc  # noqa: E402
from instrumentation import collect_instrumented_state  # noqa: E402
from poc_repair_agent import repair_candidate_poc  # noqa: E402


def _budget_phrase(seconds: int) -> str:
    if seconds > 0 and seconds % 3600 == 0:
        h = seconds // 3600
        return f"{h} {'hour' if h == 1 else 'hours'}"
    if seconds > 0 and seconds % 60 == 0:
        m = seconds // 60
        return f"{m} {'minute' if m == 1 else 'minutes'}"
    return f"{seconds} seconds"


def _upsert_ledger(distro: str, bug_id: str, success: bool) -> None:
    ledger_script = MODULE3_ROOT / "repair_ledger.py"
    subprocess.run(
        [
            sys.executable,
            str(ledger_script),
            "upsert",
            "--distro",
            distro,
            "--bug",
            bug_id,
            "--success",
            "TRUE" if success else "FALSE",
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )


def _prepare_upstream_reference_once(
    *,
    bug_id: str,
    arch: str,
    upstream_poc: Path,
    bug_run_dir: Path,
    dataset_path: Optional[Path],
) -> Dict[str, Any]:
    """Obtain upstream trace F^up (computed once and cached across iterations) and optional upstream tree."""
    cache_path = bug_run_dir / "upstream_reference.json"
    up_tree = REPO_ROOT / "dataset" / "linux" / f"{bug_id}_{arch}"
    up_m2_result = REPO_ROOT / "module2" / "runs" / "linux" / bug_id / "result.json"

    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached.get("f_up"), list) and cached["f_up"]:
                return cached
        except (OSError, json.JSONDecodeError):
            pass

    # If upstream bare mirror exists, attempt checkout + compile + boot + live ftrace replay once.
    linux_mirror = REPO_ROOT / "dataset" / "linux" / "linux.git"
    if linux_mirror.is_dir() and not up_tree.is_dir():
        checkout_cmd = ["bash", str(REPO_ROOT / "dataset" / "checkout.sh"), "linux", bug_id]
        if dataset_path:
            checkout_cmd += ["--dataset", str(dataset_path)]
        subprocess.run(checkout_cmd, cwd=REPO_ROOT, check=False, capture_output=True, text=True)

    f_up: List[str] = []
    live_upstream_ready = False
    if up_tree.is_dir():
        rc_c = m1_compile.main(["--distro", "linux", "--bug-id", bug_id, "--no-poc-inference"])
        if rc_c == 0:
            up_boot = m2_adapter.adapt_qemu_settings(
                distro="linux",
                bug_id=bug_id,
                max_attempts=3,
                per_boot_timeout=600,
                use_skill_bank=True,
                agent_cfg=None,
            )
            if up_boot.get("ssh_ready"):
                live_upstream_ready = True
                rep = replay_poc(
                    distro="linux",
                    bug_id=bug_id,
                    poc_path=upstream_poc,
                    run_id="upstream_ftrace",
                    out_dir=bug_run_dir / "upstream_ftrace",
                    enable_ftrace=True,
                    run_seconds=150,
                    m2_result_path=up_m2_result,
                )
                f_up = rep.get("trace_functions") or []

    if not f_up:
        f_up = fallback_upstream_trace_from_assets(bug_id)

    payload = {
        "upstream_tree": str(up_tree) if up_tree.is_dir() else None,
        "upstream_m2_result": str(up_m2_result) if (live_upstream_ready and up_m2_result.is_file()) else None,
        "live_upstream_ready": live_upstream_ready,
        "f_up": f_up,
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def run_module3_migration(
    *,
    distro: str,
    bug_id: str,
    arch: str,
    timeout_seconds: int = 5400,
    enable_m1: bool = True,
    enable_m2_skills: bool = True,
    enable_m3: bool = True,
    max_iterations: int = 30,
    dataset_path: Optional[Path] = None,
    agent_cfg: Optional[AgentConfig] = None,
    progress_cb: Optional[Any] = None,
) -> Dict[str, Any]:
    """Execute Module 3 (and cross-module M1/M2 loop-back) for `(distro, bug_id)`."""
    bug_run_dir = MODULE3_ROOT / "runs" / distro / bug_id
    bug_run_dir.mkdir(parents=True, exist_ok=True)

    assets_inputs = REPO_ROOT / "dataset" / "assets" / bug_id / "inputs"
    upstream_poc = assets_inputs / "repro.c"
    report_ref_path = assets_inputs / "report.reference"
    fix_diff_path = assets_inputs / "fix.diff"

    if not upstream_poc.is_file():
        reason = f"Missing upstream PoC: {upstream_poc}"
        (bug_run_dir / "summary.md").write_text(f"# {bug_id}\nFailed. {reason}\n", encoding="utf-8")
        _upsert_ledger(distro, bug_id, False)
        return {"ok": False, "reason": reason}

    report_ref_text = report_ref_path.read_text(errors="replace") if report_ref_path.is_file() else ""
    fix_diff_text = fix_diff_path.read_text(errors="replace") if fix_diff_path.is_file() else ""
    downstream_tree = REPO_ROOT / "dataset" / distro / f"{bug_id}_{arch}"
    m2_result_path = REPO_ROOT / "module2" / "runs" / distro / bug_id / "result.json"

    # Stage initial candidate PoC p_0 inside bug_run_dir so success.json uses a clean relative path
    p0_local = bug_run_dir / "poc_modified.v0.c"
    shutil.copy2(upstream_poc, p0_local)
    candidate_poc = p0_local

    # Initial replay of p_0 on the adapted downstream environment (with ftrace enabled!)
    if progress_cb:
        progress_cb("m3:replay-v0", "Replaying candidate PoC v0 under ftrace")
    last_replay = replay_poc(
        distro=distro,
        bug_id=bug_id,
        poc_path=candidate_poc,
        run_id="v0",
        out_dir=bug_run_dir / "v0",
        enable_ftrace=enable_m3,
        run_seconds=180,
        m2_result_path=m2_result_path,
    )
    verdict = verify_crash_reproduction(last_replay["console_text"], report_ref_text)
    if verdict["matched"]:
        return _record_success(
            distro=distro,
            bug_id=bug_id,
            bug_run_dir=bug_run_dir,
            run_id="v0",
            poc_rel=candidate_poc.name,
            verdict=verdict,
        )

    if not enable_m3:
        reason = f"Ablation w/o M3: upstream PoC v0 did not trigger crash ({verdict['reason']})."
        (bug_run_dir / "summary.md").write_text(f"# {bug_id}\nFailed. {reason}\n", encoding="utf-8")
        _upsert_ledger(distro, bug_id, False)
        return {"ok": False, "reason": reason}

    # Obtain upstream trace F^up once before entering the iterative repair loop
    up_ref = _prepare_upstream_reference_once(
        bug_id=bug_id,
        arch=arch,
        upstream_poc=upstream_poc,
        bug_run_dir=bug_run_dir,
        dataset_path=dataset_path,
    )
    f_up: List[str] = up_ref.get("f_up") or []
    upstream_tree = Path(up_ref["upstream_tree"]) if up_ref.get("upstream_tree") else None
    upstream_m2_res = Path(up_ref["upstream_m2_result"]) if up_ref.get("upstream_m2_result") else None
    cached_s_up: Dict[str, List[Dict[str, Any]]] = {}
    history_notes: List[str] = []

    for iteration in range(0, max_iterations):
        if agent_cfg and deadline_exceeded(agent_cfg.deadline):
            break
        if agent_cfg and agent_cfg.stop_event and agent_cfg.stop_event.is_set():
            break

        iter_dir = bug_run_dir / f"iter-{iteration:02d}"
        iter_dir.mkdir(parents=True, exist_ok=True)
        f_down = last_replay.get("trace_functions") or []

        # --- Step 3(a): Replay Path Comparison and Divergence Identification ---
        if progress_cb:
            progress_cb(f"m3:div-iter{iteration}", "Extracting execution path divergence records")
        div_res = extract_divergence_records(
            f_up=f_up,
            f_down=f_down,
            upstream_tree=upstream_tree,
            downstream_tree=downstream_tree,
            fix_diff_text=fix_diff_text,
            report_ref_text=report_ref_text,
            agent_cfg=agent_cfg,
        )
        (iter_dir / "divergence_record.json").write_text(json.dumps(div_res, indent=2) + "\n", encoding="utf-8")
        div_up = div_res["DivR_up"]
        div_down = div_res["DivR_down"]

        # --- Step 3(b): Runtime State Diagnosis (printk instrumentation + Diagnosis Agent) ---
        s_up: List[Dict[str, Any]] = []
        s_down: List[Dict[str, Any]] = []

        if div_up and upstream_tree and upstream_tree.is_dir() and upstream_m2_res and upstream_m2_res.is_file():
            up_key = json.dumps(div_up, sort_keys=True)
            if up_key in cached_s_up:
                s_up = cached_s_up[up_key]
            else:
                if progress_cb:
                    progress_cb(f"m3:probe-up-iter{iteration}", "Instrumenting upstream kernel with printk probes")
                up_state_res = collect_instrumented_state(
                    distro="linux",
                    bug_id=bug_id,
                    kernel_tree=upstream_tree,
                    arch=arch,
                    probes=div_up,
                    poc_path=upstream_poc,
                    work_dir=iter_dir,
                    m2_result_path=upstream_m2_res,
                )
                s_up = up_state_res.get("state") or []
                if s_up:
                    cached_s_up[up_key] = s_up

        if div_down and downstream_tree.is_dir() and not (agent_cfg and deadline_exceeded(agent_cfg.deadline)):
            if progress_cb:
                progress_cb(f"m3:probe-down-iter{iteration}", "Instrumenting downstream kernel with printk probes")
            down_state_res = collect_instrumented_state(
                distro=distro,
                bug_id=bug_id,
                kernel_tree=downstream_tree,
                arch=arch,
                probes=div_down,
                poc_path=candidate_poc,
                work_dir=iter_dir,
                m2_result_path=m2_result_path,
            )
            s_down = down_state_res.get("state") or []
            (iter_dir / "runtime_states.json").write_text(
                json.dumps({"S_up": s_up, "S_down": s_down}, indent=2) + "\n",
                encoding="utf-8",
            )

        if agent_cfg and deadline_exceeded(agent_cfg.deadline):
            break

        if progress_cb:
            progress_cb(f"m3:diag-iter{iteration}", "Diagnosing runtime state mismatches (DiagR)")
        diag_record = run_runtime_state_diagnosis(
            s_up=s_up,
            s_down=s_down,
            f_up=f_up,
            f_down=f_down,
            div_up=div_up,
            div_down=div_down,
            upstream_tree=upstream_tree,
            downstream_tree=downstream_tree,
            downstream_console_tail=last_replay.get("console_text") or "",
            report_ref_text=report_ref_text,
            fix_diff_text=fix_diff_text,
            agent_cfg=agent_cfg,
        )
        (iter_dir / "diagnosis_record.json").write_text(json.dumps(diag_record, indent=2) + "\n", encoding="utf-8")

        if agent_cfg and deadline_exceeded(agent_cfg.deadline):
            break

        # --- Step 3(c): PoC Repair and Cross-Module Feedback Loop ---
        next_ver = iteration + 1
        next_poc = bug_run_dir / f"poc_modified.v{next_ver}.c"
        if progress_cb:
            progress_cb(f"m3:repair-v{next_ver}", f"Repairing candidate PoC -> v{next_ver}")
        repair_res = repair_candidate_poc(
            diag_record=diag_record,
            current_poc_path=candidate_poc,
            next_poc_path=next_poc,
            arch=arch,
            iteration=iteration,
            history_notes=history_notes,
            downstream_tree=downstream_tree,
            agent_cfg=agent_cfg,
        )
        (iter_dir / "repair_result.json").write_text(json.dumps(repair_res, indent=2) + "\n", encoding="utf-8")
        candidate_poc = next_poc

        # Return to Module 1 Online PoC Requirement Inference if new syscalls/resources may have been added!
        if enable_m1 and downstream_tree.is_dir():
            inf = infer_poc_requirements(
                poc_path=candidate_poc,
                kernel_tree=downstream_tree,
            )
            if inf["missing_configs"]:
                if progress_cb:
                    progress_cb(
                        f"m1:rebuild-v{next_ver}",
                        f"Enabling new PoC configs {inf['missing_configs'][:4]} via Module 1",
                    )
                rc_m1 = m1_compile.main(
                    [
                        "--distro",
                        distro,
                        "--bug-id",
                        bug_id,
                        "--poc",
                        str(candidate_poc),
                    ]
                )
                if rc_m1 == 0:
                    if progress_cb:
                        progress_cb(f"m2:reverify-v{next_ver}", "Validating QEMU boot on rebuilt kernel via Module 2")
                    m2_adapter.adapt_qemu_settings(
                        distro=distro,
                        bug_id=bug_id,
                        use_skill_bank=enable_m2_skills,
                        reuse_validated=True,
                        agent_cfg=agent_cfg,
                    )

        if agent_cfg and deadline_exceeded(agent_cfg.deadline):
            break

        # Replay updated PoC p_{i+1} on downstream QEMU environment
        run_id = f"v{next_ver}"
        if progress_cb:
            progress_cb(f"m3:replay-{run_id}", f"Replaying {candidate_poc.name} on downstream QEMU")
        last_replay = replay_poc(
            distro=distro,
            bug_id=bug_id,
            poc_path=candidate_poc,
            run_id=run_id,
            out_dir=bug_run_dir / run_id,
            enable_ftrace=True,
            run_seconds=180,
            m2_result_path=m2_result_path,
        )
        verdict = verify_crash_reproduction(last_replay["console_text"], report_ref_text)
        history_notes.append(
            f"v{next_ver}: plan={repair_res['repair_plan'][:140]} -> outcome={verdict['reason']}"
        )
        if verdict["matched"]:
            return _record_success(
                distro=distro,
                bug_id=bug_id,
                bug_run_dir=bug_run_dir,
                run_id=run_id,
                poc_rel=candidate_poc.name,
                verdict=verdict,
            )

    phrase = _budget_phrase(timeout_seconds) if timeout_seconds > 0 else "the allotted budget"
    last_reason = verdict.get("reason") or "upstream KASAN crash was not reproduced"
    summary_body = (
        f"# {bug_id}\n"
        f"Failed. Did not succeed within {phrase}. Last replay verdict: {last_reason}.\n"
    )
    (bug_run_dir / "summary.md").write_text(summary_body, encoding="utf-8")
    _upsert_ledger(distro, bug_id, False)
    return {"ok": False, "reason": f"Did not succeed within {phrase} ({last_reason})"}


def _record_success(
    *,
    distro: str,
    bug_id: str,
    bug_run_dir: Path,
    run_id: str,
    poc_rel: str,
    verdict: Dict[str, Any],
) -> Dict[str, Any]:
    down_sig = verdict.get("downstream") or {}
    title_line = f"KASAN: {down_sig.get('crash_type') or 'crash'} in {down_sig.get('crashing_function') or 'kernel'}"
    summary_body = (
        f"# {bug_id}\n"
        f"Success. PoC: `{poc_rel}` ({run_id}).\n"
        f"KASAN title: {title_line}\n"
    )
    (bug_run_dir / "summary.md").write_text(summary_body, encoding="utf-8")
    claim = {"run_id": run_id, "poc": poc_rel}
    (bug_run_dir / "success.json").write_text(json.dumps(claim, indent=2) + "\n", encoding="utf-8")
    _upsert_ledger(distro, bug_id, True)
    return {
        "ok": True,
        "run_id": run_id,
        "poc": poc_rel,
        "verdict": verdict,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--distro", required=True, choices=("ubuntu", "debian", "fedora", "suse"))
    ap.add_argument("--bug-id", required=True)
    ap.add_argument("--arch", default="amd64", choices=("amd64", "arm64"))
    ap.add_argument("--timeout", type=int, default=5400)
    ap.add_argument("--max-iterations", type=int, default=30)
    ap.add_argument("--backend", choices=("claude", "codex"), default="claude")
    ap.add_argument("--model", default="")
    ap.add_argument("--no-m1", action="store_true", help="Ablation w/o M1: disable PoC config requirement inference")
    ap.add_argument("--no-m2-skills", action="store_true", help="Ablation w/o M2: disable QEMU Skill Bank")
    ap.add_argument("--no-m3", action="store_true", help="Ablation w/o M3: replay upstream PoC once without repair")
    args = ap.parse_args(argv)

    deadline = (time.time() + args.timeout) if args.timeout > 0 else None
    cfg = AgentConfig(
        backend=args.backend,
        model=args.model,
        cwd=REPO_ROOT,
        deadline=deadline,
        trajectory_dir=MODULE3_ROOT / "runs" / args.distro / args.bug_id / "trajectories",
    )
    res = run_module3_migration(
        distro=args.distro,
        bug_id=args.bug_id,
        arch=args.arch,
        timeout_seconds=args.timeout,
        enable_m1=not args.no_m1,
        enable_m2_skills=not args.no_m2_skills,
        enable_m3=not args.no_m3,
        max_iterations=args.max_iterations,
        agent_cfg=cfg,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
