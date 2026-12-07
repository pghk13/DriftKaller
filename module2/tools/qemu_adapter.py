#!/usr/bin/env python3
"""Module 2: QEMU Settings Adaptation Orchestrator (Paper Sec. 4.3, Fig. 6, Fig. 7, Fig. 8).

Two-step workflow:
  (a) Initial QEMU Execution:
      Boots the compiled kernel image from Module 1 using previously validated QEMU
      settings (when returning from Module 3 -> Module 1) or initial upstream QEMU
      settings (with `earlyprintk=serial`, `console=ttyS0`, `systemd.show_status=1`,
      `systemd.log_target=console`). If `ssh_ready=true`, finishes immediately.
  (b) Skill-Guided QEMU Settings Refinement:
      Maintains Trajectory Pool T = {tau_1, ..., tau_n}. On each boot failure,
      retrieves matching skills from the Skill Bank (`references/qemu-boot-exp/`)
      and invokes the **Refine Agent** (Fig. 7a) to produce Diagnosis, Repair Plan,
      and Refined QEMU Settings, re-attempting boot until `ssh_ready=true` or the
      budget ends.
      Once adaptation succeeds after >= 1 failed attempts, feeds T to the
      **Skill Evolution Agent** (Fig. 7b) to contrast failed trajectories with the
      successful trajectory and write distilled skills back into the Skill Bank.
      A run that never boots does NOT update the Skill Bank.
"""
from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

TOOLS_DIR = Path(__file__).resolve().parent
MODULE2_ROOT = TOOLS_DIR.parent
REPO_ROOT = MODULE2_ROOT.parent
MODULE1_COMPILE = REPO_ROOT / "module1" / "tools" / "compile.py"

sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(TOOLS_DIR))

from llm_agent import AgentConfig, deadline_exceeded, remaining_seconds, run_role_agent  # noqa: E402
import qemu_run as qrun  # noqa: E402
import skill_bank as sb  # noqa: E402

# Exact prompt from Paper Fig. 7(a): Refine Agent Prompt
REFINE_AGENT_PROMPT = """\
Task: Given a failure context, upstream QEMU settings, downstream kernel, and relevant skills from the Skill Bank, diagnose the root cause of the boot failure and generate a repair plan, and then based on this repair plan, produce refined QEMU settings for the next attempt.
Inputs: Boot failure context, upstream QEMU settings, downstream kernel, relevant skills retrieved from the Skill Bank (may be empty if no matching skill exists)
Outputs:
(1) Diagnosis: The root cause of the boot failure, including ① the use of unnecessary virtual devices or virtualization features unsupported by the host platform, ② QEMU settings or configuration option mismatches, or ③ preceding service failures that prevented the SSH service from starting.
(2) Repair Plan: The specific QEMU settings adjustments to apply (e.g., ① removing unnecessary virtual devices or adjusting device combinations and virtualization settings, such as changing the machine type or disabling KVM; ② loading necessary modules via initrd; and ③ masking non-essential systemd services via -append).
(3) Refined QEMU Settings: The complete updated QEMU command-line / machine settings ready for the next boot attempt.
"""

# Exact prompt from Paper Fig. 7(b): Skill Evolution Agent Prompt
SKILL_EVOLUTION_AGENT_PROMPT = """\
Task: Given the Trajectory Pool T = {tau_1, ..., tau_n} from a successfully resolved QEMU settings adaptation, where tau_n is the successful trajectory and {tau_1, ..., tau_{n-1}} are the failed ones, contrast them to identify failure causes, extract the key insight behind the successful adjustment, and distill the analysis into a structured skill for the Skill Bank.
Inputs: Failed adaptation trajectories {tau_1, ..., tau_{n-1}} (each tau_i contains the boot failure context, the diagnosis and repair plan, the refined QEMU settings, and the boot outcome), final successful trajectory tau_n
Outputs:
(1) Failure Analysis: For each failed trajectory tau_i (i < n), a summary of what went wrong and why the attempted adjustment did not resolve the boot failure.
(2) Success Analysis: Why the adjustment in tau_n succeeded, including the critical difference compared to the failed attempts.
(3) Skill Update: A structured skill entry consisting of the failure pattern (symptom and applicability conditions), the validated repair strategy, and the rationale, to be written into the Skill Bank for guiding future adaptations.
"""


def _read_tail(path: Optional[str], max_chars: int = 12000) -> str:
    if not path:
        return ""
    p = Path(path)
    if not p.is_file():
        return ""
    text = p.read_text(errors="replace")
    return text[-max_chars:] if len(text) > max_chars else text


def _boot_once(
    *,
    distro: str,
    bug_id: str,
    config_path: Optional[Path],
    boot_timeout: int,
    dry_run: bool = False,
) -> Dict[str, Any]:
    argv = [
        "--distro",
        distro,
        "--bug-id",
        bug_id,
        "--timeout",
        str(max(60, boot_timeout)),
    ]
    if config_path is not None:
        argv += ["--config", str(config_path)]
    if dry_run:
        argv.append("--dry-run")
    qrun.main(argv)
    res_path = qrun.case_dir(distro, bug_id) / "result.json"
    return json.loads(res_path.read_text(encoding="utf-8")) if res_path.is_file() else {"ok": False, "ssh_ready": False}


def _invoke_refine_agent(
    *,
    failure_context: str,
    failure_type_hint: Optional[str],
    current_machine: Dict[str, Any],
    kernel_config_path: Optional[Path],
    retrieved_skills: List[Dict[str, Any]],
    deterministic_candidate: Dict[str, Any],
    deterministic_rebuild: List[str],
    agent_cfg: Optional[AgentConfig],
) -> Dict[str, Any]:
    """Run the Refine Agent (Fig. 7a) with fallback to deterministic Skill Bank patching."""
    fallback = {
        "diagnosis": (
            f"Boot failed at stage {failure_type_hint or 'QEMU_BOOT'}. "
            f"Matched skills: {[s.get('id') for s in retrieved_skills] or ['none']}."
        ),
        "repair_plan": (
            f"Apply matched QEMU settings adjustments {[s.get('id') for s in retrieved_skills]}"
            + (f" and rebuild builtin {deterministic_rebuild}" if deterministic_rebuild else "")
        ),
        "refined_qemu_settings": deterministic_candidate,
        "rebuild_set_builtin": deterministic_rebuild,
    }
    if agent_cfg is None:
        return fallback

    prompt = (
        f"{REFINE_AGENT_PROMPT}\n\n"
        f"### Boot Failure Stage Hint\n{failure_type_hint or 'QEMU_BOOT'}\n\n"
        f"### Boot Failure Context (console.log tail)\n```\n{failure_context[-8000:]}\n```\n\n"
        f"### Current QEMU Machine Settings (JSON)\n```json\n{json.dumps(current_machine, indent=2)}\n```\n\n"
        f"### Downstream Kernel .config Path\n{kernel_config_path or '(unavailable)'}\n\n"
        f"### Relevant Skills Retrieved from Skill Bank\n```json\n{json.dumps(retrieved_skills, indent=2)}\n```\n\n"
        "Return a single JSON object in a ```json``` block with exact keys:\n"
        '{\n'
        '  "diagnosis": "...",\n'
        '  "repair_plan": "...",\n'
        '  "refined_qemu_settings": { ... updated machine dict keeping image.file and image.sshkey ... },\n'
        '  "rebuild_set_builtin": []\n'
        '}\n'
    )
    try:
        resp = run_role_agent(
            role_slug="m2_qemu_refine",
            prompt=prompt,
            system_instructions=(
                "Diagnose the QEMU boot failure without editing kernel source code. "
                "Prefer adjusting QEMU virtual hardware or kernel -append parameters (e.g. systemd.mask=) "
                "over kernel recompilation whenever possible."
            ),
            config=agent_cfg,
            allowed_tools=("Read", "Grep"),
        )
    except Exception:
        return fallback

    parsed = resp.structured
    if not isinstance(parsed, dict):
        return fallback
    refined = parsed.get("refined_qemu_settings")
    if not isinstance(refined, dict) or not isinstance(refined.get("vm"), dict):
        refined = deterministic_candidate
    else:
        # Preserve mandatory rootfs image & sshkey paths
        if "image" not in refined and "image" in current_machine:
            refined["image"] = copy.deepcopy(current_machine["image"])
        if "target" not in refined and "target" in current_machine:
            refined["target"] = current_machine["target"]
    rebuild = parsed.get("rebuild_set_builtin")
    if not isinstance(rebuild, list):
        rebuild = deterministic_rebuild
    return {
        "diagnosis": str(parsed.get("diagnosis") or fallback["diagnosis"]),
        "repair_plan": str(parsed.get("repair_plan") or fallback["repair_plan"]),
        "refined_qemu_settings": refined,
        "rebuild_set_builtin": [str(s) for s in rebuild if s],
    }


def _invoke_skill_evolution_agent(
    *,
    trajectory_pool: List[Dict[str, Any]],
    agent_cfg: Optional[AgentConfig],
    bank_dir: Path,
) -> Optional[Dict[str, Any]]:
    """Run the Skill Evolution Agent (Fig. 7b) after a successful multi-attempt boot adaptation."""
    if len(trajectory_pool) < 2 or agent_cfg is None:
        return None
    failed_trajs = trajectory_pool[:-1]
    success_traj = trajectory_pool[-1]
    if not success_traj.get("ssh_ready"):
        return None

    prompt = (
        f"{SKILL_EVOLUTION_AGENT_PROMPT}\n\n"
        f"### Failed Adaptation Trajectories {{tau_1, ..., tau_{{n-1}}}}\n"
        f"```json\n{json.dumps(failed_trajs, indent=2)}\n```\n\n"
        f"### Final Successful Trajectory tau_n\n"
        f"```json\n{json.dumps(success_traj, indent=2)}\n```\n\n"
        "Return a single JSON object in a ```json``` block with keys:\n"
        '{\n'
        '  "failure_analysis": ["..."],\n'
        '  "success_analysis": "...",\n'
        '  "skill_update": {\n'
        '    "is_novel": true,\n'
        '    "id": "kebab-case-skill-id",\n'
        '    "failure_type": "QEMU_BOOT or QEMU_SSH or QEMU_DEVICE",\n'
        '    "priority": 35,\n'
        '    "log_hints": ["substring from failure log"],\n'
        '    "when": {"logs_any": ["..."], "config": [], "qemu": []},\n'
        '    "then": {"cmdline.ensure": ["..."]},\n'
        '    "do_not": ["..."],\n'
        '    "validate": ["SSH ready"],\n'
        '    "rationale": "..."\n'
        '  }\n'
        '}\n'
    )
    try:
        resp = run_role_agent(
            role_slug="m2_skill_evolution",
            prompt=prompt,
            system_instructions="Distill contrastive QEMU boot repair experience into a reusable structured skill.",
            config=agent_cfg,
            allowed_tools=("Read",),
        )
    except Exception:
        return None

    parsed = resp.structured
    if not isinstance(parsed, dict):
        return None
    skill_update = parsed.get("skill_update")
    if isinstance(skill_update, dict) and skill_update.get("is_novel", True) and skill_update.get("id"):
        saved_path = sb.persist_distilled_skill(skill_update, bank_dir=bank_dir)
        if saved_path is not None:
            parsed["persisted_skill_path"] = str(saved_path)
    return parsed


def adapt_qemu_settings(
    *,
    distro: str,
    bug_id: str,
    max_attempts: int = 6,
    per_boot_timeout: int = 900,
    use_skill_bank: bool = True,
    reuse_validated: bool = True,
    dry_run: bool = False,
    agent_cfg: Optional[AgentConfig] = None,
    bank_dir: Path = sb.DEFAULT_BANK_DIR,
) -> Dict[str, Any]:
    """Execute Module 2 (Initial QEMU Execution + Skill-Guided QEMU Settings Refinement)."""
    case = qrun.case_dir(distro, bug_id)
    case.mkdir(parents=True, exist_ok=True)
    pool_path = case / "trajectory_pool.json"

    # Re-use previously validated QEMU settings first if returning from Module 3 -> Module 1 rebuild
    initial_config: Optional[Path] = None
    prev_result_path = case / "result.json"
    if reuse_validated and prev_result_path.is_file():
        try:
            prev = json.loads(prev_result_path.read_text(encoding="utf-8"))
            if prev.get("ssh_ready") and prev.get("runner_config") and Path(prev["runner_config"]).is_file():
                initial_config = Path(prev["runner_config"])
        except (OSError, json.JSONDecodeError):
            initial_config = None

    # Step 2(a): Initial QEMU Execution
    rem = remaining_seconds(agent_cfg.deadline) if agent_cfg else None
    eff_timeout = min(per_boot_timeout, int(rem)) if rem is not None else per_boot_timeout
    result = _boot_once(
        distro=distro,
        bug_id=bug_id,
        config_path=initial_config,
        boot_timeout=max(60, eff_timeout),
        dry_run=dry_run,
    )
    if dry_run or result.get("ssh_ready"):
        return result

    trajectory_pool: List[Dict[str, Any]] = []
    runner_cfg_path = Path(result["runner_config"]) if result.get("runner_config") else None
    runner_doc = json.loads(runner_cfg_path.read_text(encoding="utf-8")) if (runner_cfg_path and runner_cfg_path.is_file()) else {}
    current_machine = runner_doc.get("machine") or {}
    kcfg_path = Path(result["kernel_config"]) if result.get("kernel_config") else None

    trajectory_pool.append(
        {
            "attempt": 0,
            "failure_type_hint": result.get("failure_type_hint"),
            "failure_context": _read_tail(result.get("console_log"), 4000),
            "diagnosis": "Initial QEMU execution with upstream/default QEMU settings failed to reach SSH.",
            "repair_plan": "Proceed to Skill-Guided QEMU Settings Refinement.",
            "refined_qemu_settings": current_machine,
            "boot_outcome": result.get("status"),
            "ssh_ready": False,
        }
    )
    pool_path.write_text(json.dumps(trajectory_pool, indent=2) + "\n", encoding="utf-8")

    # Step 2(b): Skill-Guided QEMU Settings Refinement
    for attempt_idx in range(1, max_attempts + 1):
        if agent_cfg and deadline_exceeded(agent_cfg.deadline):
            break
        if agent_cfg and agent_cfg.stop_event and agent_cfg.stop_event.is_set():
            break

        console_tail = _read_tail(result.get("console_log"), 12000)
        run_tail = _read_tail(result.get("run_log"), 4000)
        combined_logs = console_tail + "\n" + run_tail
        fhint = result.get("failure_type_hint")

        retrieved: List[Dict[str, Any]] = []
        if use_skill_bank:
            retrieved = sb.retrieve_skills(
                failure_type_hint=fhint,
                logs=combined_logs,
                kernel_config_path=kcfg_path,
                machine=current_machine,
                bank_dir=bank_dir,
            )

        det_machine, applied_ids, det_rebuild = sb.apply_skill_patches(
            current_machine,
            retrieved,
            kernel_config_path=kcfg_path,
        )

        refinement = _invoke_refine_agent(
            failure_context=combined_logs,
            failure_type_hint=fhint,
            current_machine=current_machine,
            kernel_config_path=kcfg_path,
            retrieved_skills=retrieved,
            deterministic_candidate=det_machine,
            deterministic_rebuild=det_rebuild,
            agent_cfg=agent_cfg,
        )
        next_machine = refinement["refined_qemu_settings"]
        rebuild_syms = refinement["rebuild_set_builtin"]

        if rebuild_syms:
            cmd = [sys.executable, str(MODULE1_COMPILE), "--distro", distro, "--bug-id", bug_id]
            for sym in rebuild_syms:
                cmd += ["--set-builtin", sym]
            subprocess.run(cmd, cwd=REPO_ROOT, check=False)

        skill_tag = "+".join(applied_ids[:3]) if applied_ids else f"refine{attempt_idx}"
        repair_cfg_path = case / f"repair-{skill_tag}.json"
        repair_cfg_path.write_text(json.dumps({"machine": next_machine}, indent=2) + "\n", encoding="utf-8")

        rem = remaining_seconds(agent_cfg.deadline) if agent_cfg else None
        eff_timeout = min(per_boot_timeout, int(rem)) if rem is not None else per_boot_timeout
        result = _boot_once(
            distro=distro,
            bug_id=bug_id,
            config_path=repair_cfg_path,
            boot_timeout=max(60, eff_timeout),
            dry_run=False,
        )
        if repair_cfg_path.is_file():
            repair_cfg_path.unlink(missing_ok=True)

        current_machine = next_machine
        trajectory_pool.append(
            {
                "attempt": attempt_idx,
                "failure_type_hint": result.get("failure_type_hint"),
                "retrieved_skills": [s.get("id") for s in retrieved],
                "failure_context": _read_tail(result.get("console_log"), 4000),
                "diagnosis": refinement["diagnosis"],
                "repair_plan": refinement["repair_plan"],
                "refined_qemu_settings": next_machine,
                "boot_outcome": result.get("status"),
                "ssh_ready": bool(result.get("ssh_ready")),
            }
        )
        pool_path.write_text(json.dumps(trajectory_pool, indent=2) + "\n", encoding="utf-8")

        if result.get("ssh_ready"):
            break

    # Skill Evolution Agent runs ONLY when boot succeeded after >= 1 failed attempt (and skill bank is enabled)
    if result.get("ssh_ready") and use_skill_bank and len(trajectory_pool) >= 2:
        evo = _invoke_skill_evolution_agent(
            trajectory_pool=trajectory_pool,
            agent_cfg=agent_cfg,
            bank_dir=bank_dir,
        )
        if evo is not None:
            (case / "skill_evolution.json").write_text(json.dumps(evo, indent=2) + "\n", encoding="utf-8")

    return result


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--distro", required=True)
    ap.add_argument("--bug-id", required=True)
    ap.add_argument("--max-attempts", type=int, default=6)
    ap.add_argument("--boot-timeout", type=int, default=900)
    ap.add_argument(
        "--no-skill-bank",
        action="store_true",
        help="Ablation (w/o M2): disable Skill Bank retrieval and Skill Evolution Agent writeback.",
    )
    ap.add_argument("--no-reuse-validated", action="store_true")
    ap.add_argument("--backend", choices=("claude", "codex", "deterministic"), default="claude")
    ap.add_argument("--model", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    agent_cfg = None
    if args.backend != "deterministic" and not args.dry_run:
        agent_cfg = AgentConfig(
            backend=args.backend,
            model=args.model,
            cwd=REPO_ROOT,
            trajectory_dir=qrun.case_dir(args.distro, args.bug_id) / "trajectories",
        )

    res = adapt_qemu_settings(
        distro=args.distro,
        bug_id=args.bug_id,
        max_attempts=args.max_attempts,
        per_boot_timeout=args.boot_timeout,
        use_skill_bank=not args.no_skill_bank,
        reuse_validated=not args.no_reuse_validated,
        dry_run=args.dry_run,
        agent_cfg=agent_cfg,
    )
    return 0 if (args.dry_run or res.get("ssh_ready")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
