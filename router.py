"""Choose a worker from Gemini's task classification. Preview is entirely local."""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from uuid import uuid4
from codex_worker import run_codex
from config import load_config
import dispatch_log


POOLS = {"neon": "gemini", "carbon": "gemini", "claude": "claude", "gpt": "codex"}
# Order matters. A secondary choice only applies when a quota pool was excluded.
CANDIDATES = {
    "chat": ("neon",),
    "design": ("carbon", "gpt", "claude"),
    "implement": ("gpt", "neon"),
    "review": ("claude", "gpt", "carbon"),
}


def plan(kind: str, override: str | None, avoid: set[str], reason: str, config: dict | None = None) -> dict:
    config = load_config() if config is None else config
    choices = CANDIDATES[kind]
    if override:
        if override not in choices:
            raise ValueError(f"{kind} supports these workers: {', '.join(choices)}")
        choices = (override,)
    for worker in choices:
        pool = POOLS[worker]
        if pool in avoid or worker in config["disabled_workers"]:
            continue
        profile = config["profiles"][worker]["hard" if reason else "standard"]
        return {
            "task": kind,
            "worker": worker,
            "quota_pool": pool,
            "model": profile["model"],
            "effort": profile["effort"],
            "native_slug": profile.get("slug"),
            "escalation_reason": reason or None,
            "access": "workspace-write" if kind == "implement" else "read-only",
            "delivery": "codex-exec" if worker == "gpt" else "antigravity-native",
        }
    raise ValueError("No eligible worker. Check disabled_workers and excluded quota pools.")


def execute_route(route: dict, workspace: Path, brief: str, config: dict) -> None:
    """Update the receipt in place; the history stores only dispatch metadata."""
    gpt = route["worker"] == "gpt"
    tracked = True
    try:
        route["dispatch_id"] = dispatch_log.create_dispatch(
            workspace, route, route["title"], "starting" if gpt else "handoff_ready"
        )
    except (OSError, sqlite3.Error) as exc:
        tracked = False
        route["dispatch_id"] = uuid4().hex
        route["history_warning"] = f"无法记录本次派工：{type(exc).__name__}"

    def record(state: str) -> None:
        if tracked:
            try:
                dispatch_log.update_dispatch(workspace, route["dispatch_id"], state)
            except (OSError, sqlite3.Error, ValueError) as exc:
                route["history_warning"] = f"未能保存派工状态 {state}：{type(exc).__name__}"

    if not gpt:
        route.update(
            status="handoff_ready", workspace=str(workspace), brief=brief,
            instruction="Use the selected model in native Antigravity. Return its actual reply to Neon.",
        )
        return

    kind = route["task"]
    role = {
        "implement": "Implement only the scoped change. Run the specified checks and report results.",
        "design": "Independently design a solution using the supplied constraints. Read-only.",
        "review": "Independently verify the evidence. Report findings and unverified claims. Read-only.",
    }[kind]
    if route["escalation_reason"]:
        role += f"\nFocus on this difficulty or failed check: {route['escalation_reason']}"
    try:
        route["reply"] = run_codex(
            f"{role}\nComplete this task directly; do not delegate or run the router.\nWorkspace: {workspace}\n\n{brief}",
            workspace=workspace, hard=bool(route["escalation_reason"]), write=kind == "implement",
            model=route["model"], effort=route["effort"], executable=config["codex_path"],
            on_started=lambda: record("running"),
        )
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt):
        record("failed")
        raise
    route["status"] = "worker_replied"
    record("worker_replied")


def main() -> int:
    if sys.argv[1:2] == ["status"]:
        return dispatch_log.status_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__, epilog="View assignment history: router.py status --help")
    parser.add_argument("kind", choices=CANDIDATES)
    parser.add_argument("--title", help="Short task name shown in chat and local dispatch history")
    parser.add_argument("--worker", choices=POOLS, help="Pin one eligible worker")
    parser.add_argument("--config", type=Path, help="Machine-local override file (default beside router.py)")
    parser.add_argument("--output", type=Path, help="Save UTF-8 JSON to a new file")
    parser.add_argument("--avoid-pool", action="append", default=[], choices=("gemini", "claude", "codex"))
    upgrade = parser.add_mutually_exclusive_group()
    upgrade.add_argument("--hard-reason", help="A specific difficulty that justifies the top tier")
    upgrade.add_argument("--failed-check", help="A substantive failed acceptance check, with evidence")
    parser.add_argument("--run", action="store_true", help="Execute Codex, or prepare a native handoff")
    parser.add_argument("--brief", type=Path, help="UTF-8 task packet with goal, scope and acceptance checks")
    parser.add_argument("--workspace", type=Path, help="Target project directory")
    args = parser.parse_args()
    reason = args.hard_reason if args.hard_reason is not None else args.failed_check
    if reason is not None and not reason.strip():
        parser.error("Give the concrete reason for escalating.")
    if args.run and (not args.brief or not args.workspace):
        parser.error("--run requires --brief and --workspace")
    output = None
    route = {}
    try:
        if args.run and (os.getenv("GEMINI_ROUTER_NATIVE_CHILD") or os.getenv("GEMINI_ROUTER_CODEX_CHILD")):
            raise ValueError("A delegated worker cannot dispatch another worker.")
        config = load_config(args.config)
        route = plan(args.kind, args.worker, set(args.avoid_pool), (reason or "").strip(), config)
        route["title"] = (dispatch_log.clean_title(args.title) if args.title is not None
                          else dispatch_log.default_title(args.kind))
        # Reserve the output before a real worker can consume quota.
        if args.output:
            output = args.output.open("x", encoding="utf-8")
        if not args.run:
            route["status"] = "preview"
        else:
            workspace = args.workspace.resolve(strict=True)
            if not workspace.is_dir():
                raise ValueError("Workspace must be a directory")
            brief = args.brief.read_text(encoding="utf-8-sig").strip()
            if not brief:
                raise ValueError("Brief is empty")
            execute_route(route, workspace, brief, config)
        result = json.dumps(route, ensure_ascii=False, indent=2)
        if output:
            output.write(result + "\n")
        print(result)
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as exc:
        receipt = {key: route[key] for key in ("dispatch_id", "title", "worker", "model", "effort", "history_warning")
                   if key in route}
        error = json.dumps(dict(receipt, status="error", message=str(exc) or "操作已中断"), ensure_ascii=False)
        if output and output.tell() == 0:
            output.write(error + "\n")
        print(error, file=sys.stderr)
        return 130 if isinstance(exc, KeyboardInterrupt) else 1
    finally:
        if output:
            output.close()
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
