#!/usr/bin/env python3
"""Helper CLI for orchestrating OpenAI Codex CLI in a Commander/Worker loop.

Supports preflight checks, starting a non-interactive `codex exec` session,
polling/parsing JSONL progress with stall detection, resuming an existing
session thread, and stopping runaway turns cleanly.

Standard library only (Python 3.9+).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def load_session(state_dir: Path) -> dict[str, Any]:
    session_path = state_dir / "session.json"
    if not session_path.exists():
        raise SystemExit(f"Session file not found: {session_path}")
    return json.loads(session_path.read_text(encoding="utf-8"))


def save_session(state_dir: Path, data: dict[str, Any]) -> None:
    session_path = state_dir / "session.json"
    tmp_path = state_dir / "session.json.tmp"
    tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(session_path)


def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def resolve_prompt(prompt: str | None, prompt_file: str | None) -> str:
    if prompt and prompt_file:
        raise SystemExit("Provide either --prompt or --prompt-file, not both.")
    if prompt_file:
        if prompt_file == "-":
            return sys.stdin.read()
        return Path(prompt_file).read_text(encoding="utf-8")
    if prompt:
        return prompt
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if data.strip():
            return data
    raise SystemExit("A prompt is required via --prompt, --prompt-file, or stdin.")


def turn_paths(state_dir: Path, turn: int) -> dict[str, Path]:
    prefix = f"turn_{turn:03d}"
    return {
        "prompt": state_dir / f"{prefix}_prompt.txt",
        "events": state_dir / f"{prefix}_events.jsonl",
        "stderr": state_dir / f"{prefix}_stderr.log",
        "last": state_dir / f"{prefix}_last.txt",
    }


def truncate(text: str, limit: int = 320) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def parse_events(events_path: Path, tail_limit: int = 15) -> dict[str, Any]:
    thread_id: str | None = None
    turn_completed = False
    turn_failed = False
    failure_message: str | None = None
    usage: dict[str, Any] | None = None
    last_agent_message: str | None = None

    counts = {
        "total_events": 0,
        "commands": 0,
        "file_changes": 0,
        "agent_messages": 0,
        "errors": 0,
        "reconnects": 0,
    }
    recent: list[dict[str, Any]] = []

    if events_path.exists():
        raw = events_path.read_text(encoding="utf-8", errors="replace")
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                # Ignore partial line while Codex is actively streaming
                continue
            if not isinstance(ev, dict):
                continue

            counts["total_events"] += 1
            ev_type = ev.get("type", "")

            if ev_type == "thread.started":
                tid = ev.get("thread_id")
                if isinstance(tid, str) and tid:
                    thread_id = tid
                recent.append({"type": ev_type, "thread_id": thread_id})

            elif ev_type == "turn.completed":
                turn_completed = True
                if isinstance(ev.get("usage"), dict):
                    usage = ev["usage"]
                recent.append({"type": ev_type, "usage": usage})

            elif ev_type == "turn.failed":
                turn_failed = True
                err = ev.get("error")
                if isinstance(err, dict):
                    failure_message = str(err.get("message", ""))
                else:
                    failure_message = str(err or "turn failed")
                counts["errors"] += 1
                recent.append({"type": ev_type, "message": truncate(failure_message)})

            elif ev_type == "error":
                msg = str(ev.get("message", ""))
                if "reconnecting" in msg.lower():
                    counts["reconnects"] += 1
                else:
                    counts["errors"] += 1
                recent.append({"type": ev_type, "message": truncate(msg)})

            elif ev_type in ("item.started", "item.updated", "item.completed"):
                item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                item_type = str(item.get("type", ""))

                if item_type == "agent_message" and ev_type == "item.completed":
                    text = str(item.get("text", ""))
                    if text:
                        last_agent_message = text
                        counts["agent_messages"] += 1
                        recent.append({"type": "agent_message", "text": truncate(text, 400)})

                elif item_type == "command_execution" and ev_type in ("item.started", "item.completed"):
                    cmd = str(item.get("command", ""))
                    exit_code = item.get("exit_code")
                    if ev_type == "item.started":
                        counts["commands"] += 1
                    entry: dict[str, Any] = {
                        "type": f"command.{ev_type.split('.')[1]}",
                        "command": truncate(cmd, 200),
                    }
                    if exit_code is not None:
                        entry["exit_code"] = exit_code
                    recent.append(entry)

                elif item_type == "file_change" and ev_type == "item.completed":
                    counts["file_changes"] += 1
                    changes = item.get("changes")
                    summary = ""
                    if isinstance(changes, list):
                        paths = [str(c.get("path", "")) for c in changes if isinstance(c, dict)]
                        summary = ", ".join(p for p in paths if p)
                    elif item.get("path"):
                        summary = str(item.get("path"))
                    recent.append({"type": "file_change", "paths": truncate(summary, 240)})

                elif item_type in ("mcp_tool_call", "web_search", "plan_update") and ev_type == "item.completed":
                    recent.append({"type": item_type, "id": item.get("id")})

    return {
        "thread_id": thread_id,
        "turn_completed": turn_completed,
        "turn_failed": turn_failed,
        "failure_message": failure_message,
        "usage": usage,
        "last_agent_message": last_agent_message,
        "counts": counts,
        "recent_events": recent[-tail_limit:] if tail_limit > 0 else [],
    }


def compute_status(state_dir: Path, tail_limit: int = 15, stall_sec: int = 120) -> dict[str, Any]:
    session = load_session(state_dir)
    turn = int(session.get("turn", 1))
    paths = turn_paths(state_dir, turn)
    parsed = parse_events(paths["events"], tail_limit=tail_limit)

    thread_id = parsed["thread_id"] or session.get("thread_id")
    if thread_id and session.get("thread_id") != thread_id:
        session["thread_id"] = thread_id
        save_session(state_dir, session)

    pid = session.get("pid")
    alive = is_pid_alive(pid)
    now = time.time()
    started_at = float(session.get("turn_started_at", now))
    elapsed_sec = round(max(0.0, now - started_at), 1)

    mtimes = [started_at]
    for key in ("events", "stderr", "last"):
        p = paths[key]
        if p.exists():
            try:
                mtimes.append(p.stat().st_mtime)
            except OSError:
                pass
    idle_sec = round(max(0.0, now - max(mtimes)), 1)

    if alive:
        state = "running"
    elif session.get("stopped"):
        state = "stopped"
    elif parsed["turn_failed"]:
        state = "failed"
    elif parsed["turn_completed"]:
        state = "completed"
    else:
        state = "exited_unknown"

    last_file_msg = read_text_safe(paths["last"]).strip()
    last_message = last_file_msg or (parsed["last_agent_message"] or "")

    stderr_lines = [ln for ln in read_text_safe(paths["stderr"]).splitlines() if ln.strip()]
    stderr_tail = stderr_lines[-15:]

    return {
        "state": state,
        "alive": alive,
        "pid": pid,
        "turn": turn,
        "thread_id": thread_id,
        "workdir": session.get("workdir"),
        "sandbox": session.get("sandbox"),
        "elapsed_sec": elapsed_sec,
        "idle_sec": idle_sec,
        "stalled_hint": bool(alive and idle_sec >= stall_sec),
        "counts": parsed["counts"],
        "failure_message": parsed["failure_message"],
        "usage": parsed["usage"],
        "last_message": truncate(last_message, 2000) if last_message else "",
        "recent_events": parsed["recent_events"],
        "stderr_tail": stderr_tail,
        "paths": {k: str(v) for k, v in paths.items()},
    }


def build_codex_cmd(
    workdir: str,
    sandbox: str,
    last_path: Path,
    model: str | None,
    skip_git_repo_check: bool,
    extra_args: list[str],
    resume_thread_id: str | None = None,
) -> list[str]:
    # Global exec flags (-C, --sandbox, --json, -o) must appear BEFORE `resume`.
    cmd = [
        "codex",
        "exec",
        "-C",
        workdir,
        "--sandbox",
        sandbox,
        "--json",
        "-o",
        str(last_path),
    ]
    if model:
        cmd.extend(["-m", model])
    if skip_git_repo_check:
        cmd.append("--skip-git-repo-check")
    if extra_args:
        cmd.extend(extra_args)

    if resume_thread_id:
        cmd.extend(["resume", resume_thread_id, "-"])
    else:
        cmd.append("-")
    return cmd


def launch_turn(
    state_dir: Path,
    turn: int,
    cmd: list[str],
    prompt_text: str,
    session_meta: dict[str, Any],
    wait: bool,
    timeout: int,
    stall_sec: int,
) -> dict[str, Any]:
    state_dir.mkdir(parents=True, exist_ok=True)
    paths = turn_paths(state_dir, turn)
    paths["prompt"].write_text(prompt_text, encoding="utf-8")

    with (
        paths["prompt"].open("rb") as fin,
        paths["events"].open("wb") as fout,
        paths["stderr"].open("wb") as ferr,
    ):
        proc = subprocess.Popen(
            cmd,
            stdin=fin,
            stdout=fout,
            stderr=ferr,
            start_new_session=True,
        )

    session_meta.update(
        {
            "turn": turn,
            "pid": proc.pid,
            "cmd": cmd,
            "turn_started_at": time.time(),
            "stopped": False,
        }
    )
    save_session(state_dir, session_meta)

    if wait:
        deadline = time.time() + max(1, timeout)
        while time.time() < deadline:
            ret = proc.poll()
            if ret is not None:
                break
            time.sleep(1.0)

    return compute_status(state_dir, tail_limit=15, stall_sec=stall_sec)


def cmd_preflight(_args: argparse.Namespace) -> None:
    binary = shutil.which("codex")
    result: dict[str, Any] = {
        "codex_found": bool(binary),
        "codex_path": binary,
        "version": None,
        "exec_flags": {},
    }
    if binary:
        ver = subprocess.run([binary, "--version"], capture_output=True, text=True)
        result["version"] = (ver.stdout or ver.stderr).strip()
        hlp = subprocess.run([binary, "exec", "--help"], capture_output=True, text=True)
        help_text = (hlp.stdout or "") + "\n" + (hlp.stderr or "")
        for flag in ("--json", "--sandbox", "--output-last-message", "--skip-git-repo-check", "resume"):
            result["exec_flags"][flag] = flag in help_text
    print(json.dumps(result, indent=2, ensure_ascii=False))


def cmd_start(args: argparse.Namespace) -> None:
    if not shutil.which("codex"):
        raise SystemExit("`codex` CLI was not found in PATH.")

    state_dir = Path(args.state_dir).resolve()
    workdir = str(Path(args.workdir).resolve())
    prompt_text = resolve_prompt(args.prompt, args.prompt_file)
    paths = turn_paths(state_dir, 1)

    cmd = build_codex_cmd(
        workdir=workdir,
        sandbox=args.sandbox,
        last_path=paths["last"],
        model=args.model,
        skip_git_repo_check=args.skip_git_repo_check,
        extra_args=args.extra_arg or [],
        resume_thread_id=None,
    )
    session_meta = {
        "workdir": workdir,
        "sandbox": args.sandbox,
        "model": args.model,
        "skip_git_repo_check": args.skip_git_repo_check,
        "extra_args": args.extra_arg or [],
        "thread_id": None,
        "created_at": time.time(),
    }
    status = launch_turn(
        state_dir=state_dir,
        turn=1,
        cmd=cmd,
        prompt_text=prompt_text,
        session_meta=session_meta,
        wait=args.wait,
        timeout=args.timeout,
        stall_sec=args.stall_sec,
    )
    print(json.dumps(status, indent=2, ensure_ascii=False))


def cmd_resume(args: argparse.Namespace) -> None:
    if not shutil.which("codex"):
        raise SystemExit("`codex` CLI was not found in PATH.")

    state_dir = Path(args.state_dir).resolve()
    session = load_session(state_dir)

    if is_pid_alive(session.get("pid")) and not args.force:
        raise SystemExit(
            f"Previous turn PID {session.get('pid')} is still running. "
            "Wait for it, stop it first, or pass --force."
        )

    # Refresh thread_id from latest turn events if needed
    current_status = compute_status(state_dir, tail_limit=0, stall_sec=args.stall_sec)
    thread_id = args.thread_id or current_status.get("thread_id") or session.get("thread_id")
    if not thread_id:
        raise SystemExit(
            "No thread_id found in session or turn events. "
            "Pass --thread-id explicitly or start a new session."
        )

    next_turn = int(session.get("turn", 1)) + 1
    workdir = str(Path(args.workdir).resolve()) if args.workdir else str(session["workdir"])
    sandbox = args.sandbox or str(session.get("sandbox", "workspace-write"))
    model = args.model if args.model is not None else session.get("model")
    skip_git = bool(args.skip_git_repo_check or session.get("skip_git_repo_check", False))
    extra_args = args.extra_arg if args.extra_arg is not None else list(session.get("extra_args", []))

    prompt_text = resolve_prompt(args.prompt, args.prompt_file)
    paths = turn_paths(state_dir, next_turn)

    cmd = build_codex_cmd(
        workdir=workdir,
        sandbox=sandbox,
        last_path=paths["last"],
        model=model,
        skip_git_repo_check=skip_git,
        extra_args=extra_args,
        resume_thread_id=thread_id,
    )
    session.update(
        {
            "workdir": workdir,
            "sandbox": sandbox,
            "model": model,
            "skip_git_repo_check": skip_git,
            "extra_args": extra_args,
            "thread_id": thread_id,
        }
    )
    status = launch_turn(
        state_dir=state_dir,
        turn=next_turn,
        cmd=cmd,
        prompt_text=prompt_text,
        session_meta=session,
        wait=args.wait,
        timeout=args.timeout,
        stall_sec=args.stall_sec,
    )
    print(json.dumps(status, indent=2, ensure_ascii=False))


def cmd_status(args: argparse.Namespace) -> None:
    state_dir = Path(args.state_dir).resolve()
    status = compute_status(state_dir, tail_limit=args.tail, stall_sec=args.stall_sec)
    print(json.dumps(status, indent=2, ensure_ascii=False))


def cmd_stop(args: argparse.Namespace) -> None:
    state_dir = Path(args.state_dir).resolve()
    session = load_session(state_dir)
    pid = session.get("pid")
    terminated = False

    if is_pid_alive(pid):
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            os.kill(pid, signal.SIGTERM)

        deadline = time.time() + max(0.5, args.grace)
        while time.time() < deadline and is_pid_alive(pid):
            time.sleep(0.2)

        if is_pid_alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                os.kill(pid, signal.SIGKILL)
        terminated = True

    session["stopped"] = True
    save_session(state_dir, session)
    print(
        json.dumps(
            {"stopped": True, "was_running": terminated, "pid": pid, "thread_id": session.get("thread_id")},
            indent=2,
            ensure_ascii=False,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Orchestrate Codex CLI as a supervised worker.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_pre = sub.add_parser("preflight", help="Check codex CLI installation and supported exec flags.")
    p_pre.set_defaults(func=cmd_preflight)

    p_start = sub.add_parser("start", help="Start Turn 1 of a new Codex exec session.")
    p_start.add_argument("--state-dir", required=True, help="Directory for session metadata and logs.")
    p_start.add_argument("--workdir", default=".", help="Workspace directory passed via -C.")
    p_start.add_argument(
        "--sandbox",
        default="workspace-write",
        choices=["read-only", "workspace-write", "danger-full-access"],
    )
    p_start.add_argument("--model", default=None, help="Optional model override (-m).")
    p_start.add_argument("--skip-git-repo-check", action="store_true")
    p_start.add_argument("--extra-arg", action="append", default=None, help="Extra CLI flag (repeatable).")
    p_start.add_argument("--prompt", default=None, help="Inline prompt string.")
    p_start.add_argument("--prompt-file", default=None, help="Path to prompt file (or '-' for stdin).")
    p_start.add_argument("--wait", action="store_true", help="Wait for turn completion up to --timeout.")
    p_start.add_argument("--timeout", type=int, default=300, help="Max wait seconds when --wait is set.")
    p_start.add_argument("--stall-sec", type=int, default=120, help="Idle seconds before flagging stall.")
    p_start.set_defaults(func=cmd_start)

    p_res = sub.add_parser("resume", help="Send a follow-up directive to an existing Codex session.")
    p_res.add_argument("--state-dir", required=True, help="Existing session state directory.")
    p_res.add_argument("--thread-id", default=None, help="Explicit thread_id override.")
    p_res.add_argument("--workdir", default=None, help="Optional workdir override.")
    p_res.add_argument(
        "--sandbox",
        default=None,
        choices=["read-only", "workspace-write", "danger-full-access"],
    )
    p_res.add_argument("--model", default=None, help="Optional model override.")
    p_res.add_argument("--skip-git-repo-check", action="store_true")
    p_res.add_argument("--extra-arg", action="append", default=None)
    p_res.add_argument("--prompt", default=None)
    p_res.add_argument("--prompt-file", default=None)
    p_res.add_argument("--force", action="store_true", help="Resume even if previous PID looks alive.")
    p_res.add_argument("--wait", action="store_true")
    p_res.add_argument("--timeout", type=int, default=300)
    p_res.add_argument("--stall-sec", type=int, default=120)
    p_res.set_defaults(func=cmd_resume)

    p_stat = sub.add_parser("status", help="Inspect current turn status, events, and stall state.")
    p_stat.add_argument("--state-dir", required=True)
    p_stat.add_argument("--tail", type=int, default=15, help="Number of recent parsed events to return.")
    p_stat.add_argument("--stall-sec", type=int, default=120)
    p_stat.set_defaults(func=cmd_status)

    p_stop = sub.add_parser("stop", help="Stop a running or stalled Codex turn cleanly.")
    p_stop.add_argument("--state-dir", required=True)
    p_stop.add_argument("--grace", type=float, default=5.0, help="Seconds between SIGTERM and SIGKILL.")
    p_stop.set_defaults(func=cmd_stop)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
