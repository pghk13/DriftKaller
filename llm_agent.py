#!/usr/bin/env python3
"""Unified multi-agent LLM driver for DriftKaller (Claude Code SDK & Codex SDK).

Supports role-specific DriftKaller agents across Module 1, Module 2, and Module 3:
  - Module 1: Dependency Analysis Agent (Fig. 4 & Fig. 5)
  - Module 2: Refine Agent (Fig. 7a) & Skill Evolution Agent (Fig. 7b)
  - Module 3: Divergence Record Extraction Agent (Fig. 10a),
              Runtime State Diagnosis Agent (Fig. 10b),
              PoC Repair Agent (Fig. 10c)

Default backend is Claude Code SDK (`claude_agent_sdk`), matching Section 5 of
the DriftKaller paper (with `DeepSeek-V4-Flash` or caller-specified `--model`).
Also supports OpenAI Codex SDK (`openai_codex`) via `backend="codex"`.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent
DEFAULT_BACKBONE_MODEL = os.environ.get("AGENT_MODEL") or ""


@dataclass
class AgentConfig:
    backend: str = "claude"  # "claude" or "codex"
    model: str = DEFAULT_BACKBONE_MODEL
    cwd: Path = ROOT
    deadline: Optional[float] = None
    stop_event: Optional[threading.Event] = None
    trajectory_dir: Optional[Path] = None
    on_progress: Optional[Callable[[str, str], None]] = None  # (tool_or_phase, text_tail)


@dataclass
class AgentResponse:
    text: str
    structured: Optional[Dict[str, Any]] = None
    timed_out: bool = False
    session_file: Optional[Path] = None
    raw_chunks: List[str] = field(default_factory=list)


def remaining_seconds(deadline: Optional[float]) -> Optional[float]:
    if deadline is None:
        return None
    return max(0.0, deadline - time.time())


def deadline_exceeded(deadline: Optional[float]) -> bool:
    return deadline is not None and time.time() >= deadline


def extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Extract the last valid JSON object from an LLM response (fenced or bare)."""
    if not text:
        return None
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S | re.I)
    for block in reversed(fenced):
        try:
            parsed = json.loads(block)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    decoder = json.JSONDecoder()
    best: Optional[Dict[str, Any]] = None
    for match in re.finditer(r"\{", text):
        idx = match.start()
        try:
            obj, _ = decoder.raw_decode(text[idx:])
            if isinstance(obj, dict):
                best = obj
        except json.JSONDecodeError:
            continue
    return best


def extract_c_code(text: str) -> Optional[str]:
    """Extract C source code from a fenced ```c ... ``` block if present."""
    blocks = re.findall(r"```(?:c|cpp|C)\s*\n(.*?)```", text, flags=re.S)
    for block in reversed(blocks):
        if "main" in block or "#include" in block:
            return block.strip() + "\n"
    return None


def _claude_session_file(cwd: Path, session_id: str) -> Path:
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    home = Path(config) if config else Path.home() / ".claude"
    norm = unicodedata.normalize("NFC", os.path.realpath(cwd))
    name = re.sub(r"[^a-zA-Z0-9]", "-", norm)
    return home / "projects" / name / f"{session_id}.jsonl"


def _codex_rollout_file(thread_id: str) -> Optional[Path]:
    matches = sorted((Path.home() / ".codex" / "sessions").glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
    return matches[-1] if matches else None


def _save_trajectory(src: Optional[Path], dest_dir: Optional[Path], role_slug: str) -> Optional[Path]:
    if src is None or dest_dir is None or not src.is_file() or src.stat().st_size == 0:
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time() * 1000)
    dest = dest_dir / f"{ts}_{role_slug}.trajectory.jsonl"
    tmp = dest.with_suffix(".jsonl.tmp")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)
    return dest


def _run_claude(
    prompt: str,
    system_instructions: str,
    config: AgentConfig,
    allowed_tools: Sequence[str],
    role_slug: str,
    mcp_servers: Optional[Dict[str, Any]] = None,
) -> AgentResponse:
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

    session_id = str(uuid.uuid4())
    session_path = _claude_session_file(config.cwd, session_id)
    chunks: List[str] = []
    timed_out = False

    async def _go() -> None:
        nonlocal timed_out
        opts_kwargs: Dict[str, Any] = {
            "cwd": config.cwd,
            "permission_mode": "bypassPermissions",
            "allowed_tools": list(allowed_tools),
            "model": config.model or None,
            "max_turns": None,
            "system_prompt": {
                "type": "preset",
                "preset": "claude_code",
                "append": system_instructions,
            },
            "session_id": session_id,
        }
        if mcp_servers:
            opts_kwargs["mcp_servers"] = mcp_servers
        options = ClaudeAgentOptions(**opts_kwargs)
        async for message in query(prompt=prompt, options=options):
            if deadline_exceeded(config.deadline):
                timed_out = True
                break
            if config.stop_event is not None and config.stop_event.is_set():
                break
            if isinstance(message, AssistantMessage):
                for block in getattr(message, "content", []) or []:
                    if isinstance(block, TextBlock):
                        chunks.append(block.text)
                        if config.on_progress:
                            config.on_progress("", block.text)
                    name = getattr(block, "name", None)
                    if name and config.on_progress:
                        config.on_progress(str(name), "")
            elif isinstance(message, ResultMessage) and getattr(message, "result", None):
                chunks.append(str(message.result))

    try:
        asyncio.run(_go())
    except TimeoutError:
        timed_out = True
    saved = _save_trajectory(session_path, config.trajectory_dir, role_slug)
    full_text = "\n".join(chunks)
    return AgentResponse(
        text=full_text,
        structured=extract_json_object(full_text),
        timed_out=timed_out,
        session_file=saved or (session_path if session_path.is_file() else None),
        raw_chunks=chunks,
    )


def _retriable_codex_error(message: str) -> bool:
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


def _run_codex(
    prompt: str,
    system_instructions: str,
    config: AgentConfig,
    role_slug: str,
) -> AgentResponse:
    from openai_codex import ApprovalMode, Codex, Sandbox

    chunks: List[str] = []
    timed_out = False
    thread_id = ""
    delay = 5.0
    prompt_now = prompt

    try:
        with Codex() as codex:
            thread = codex.thread_start(
                approval_mode=ApprovalMode.deny_all,
                sandbox=Sandbox.full_access,
                cwd=str(config.cwd),
                model=config.model or None,
                developer_instructions=system_instructions,
            )
            thread_id = thread.id
            while True:
                if config.stop_event is not None and config.stop_event.is_set():
                    break
                if deadline_exceeded(config.deadline):
                    timed_out = True
                    break
                turn = thread.turn(prompt_now)
                failure = ""
                for event in turn.stream():
                    if deadline_exceeded(config.deadline):
                        turn.interrupt()
                        timed_out = True
                        break
                    if config.stop_event is not None and config.stop_event.is_set():
                        turn.interrupt()
                        break
                    payload = getattr(event, "payload", None)
                    item = getattr(payload, "item", None)
                    if getattr(event, "method", "") == "item/started":
                        kind = str(getattr(item, "type", "") or "")
                        if kind and config.on_progress:
                            config.on_progress(kind, "")
                    delta = getattr(payload, "delta", None)
                    if isinstance(delta, str) and delta:
                        chunks.append(delta)
                        if config.on_progress:
                            config.on_progress("", "".join(chunks))
                    if getattr(event, "method", "") == "turn/completed":
                        turn_obj = getattr(payload, "turn", None)
                        err = getattr(turn_obj, "error", None)
                        if err is not None:
                            failure = getattr(err, "message", None) or "turn failed"
                if timed_out or (config.stop_event and config.stop_event.is_set()) or not failure or not _retriable_codex_error(failure):
                    break
                end = time.time() + delay
                while time.time() < end:
                    if config.stop_event and config.stop_event.is_set():
                        break
                    if deadline_exceeded(config.deadline):
                        timed_out = True
                        break
                    time.sleep(min(1.0, end - time.time()))
                if timed_out:
                    break
                delay = min(delay * 2, 60.0)
                prompt_now = (
                    f"The previous turn was interrupted by a transient API error ({failure}). "
                    "Continue from where you stopped and return the final structured result."
                )
    finally:
        saved = _save_trajectory(_codex_rollout_file(thread_id) if thread_id else None, config.trajectory_dir, role_slug)

    full_text = "".join(chunks)
    return AgentResponse(
        text=full_text,
        structured=extract_json_object(full_text),
        timed_out=timed_out,
        session_file=saved,
        raw_chunks=chunks,
    )


def run_role_agent(
    *,
    role_slug: str,
    prompt: str,
    system_instructions: str = "",
    config: Optional[AgentConfig] = None,
    allowed_tools: Sequence[str] = ("Read", "Grep", "Glob"),
    mcp_servers: Optional[Dict[str, Any]] = None,
) -> AgentResponse:
    """Invoke a specialized DriftKaller agent role using the configured SDK."""
    cfg = config or AgentConfig()
    if deadline_exceeded(cfg.deadline):
        return AgentResponse(text="", structured=None, timed_out=True)
    backend = (cfg.backend or "claude").strip().lower()
    if backend == "codex":
        return _run_codex(prompt, system_instructions, cfg, role_slug)
    if backend == "claude":
        return _run_claude(prompt, system_instructions, cfg, allowed_tools, role_slug, mcp_servers=mcp_servers)
    raise ValueError(f"Unsupported agent backend {cfg.backend!r}; expected 'claude' or 'codex'")
