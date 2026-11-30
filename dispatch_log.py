"""Local, workspace-scoped dispatch history. No prompt, response or telemetry."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import unicodedata
from uuid import uuid4


STATES = {
    "handoff_ready": "已生成交接单",
    "starting": "准备执行",
    "running": "已发起 CLI 调用",
    "worker_replied": "已返回",
    "failed": "失败",
}
TASK_TITLES = {"chat": "日常协作", "design": "方案设计", "implement": "实现任务", "review": "独立复核"}


def _database() -> Path:
    override = os.environ.get("GEMINI_GPT_ROUTER_STATE_DIR")
    if override:
        directory = Path(override).expanduser()
    elif os.name == "nt":
        directory = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "gemini-gpt-router"
    elif sys.platform == "darwin":
        directory = Path.home() / "Library/Application Support/gemini-gpt-router"
    else:
        directory = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "gemini-gpt-router"
    return directory.resolve() / "dispatches.sqlite3"


def _workspace(path: Path) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def default_title(task: str) -> str:
    return TASK_TITLES.get(task, "子任务")


def clean_title(title: str) -> str:
    # These labels are explicit metadata. The worker never reads the brief to derive a title.
    if not isinstance(title, str) or not title.strip():
        raise ValueError("派工标题不能为空。")
    if any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in title):
        raise ValueError("派工标题不能包含控制字符或换行。")
    label = title.strip()
    if len(label) > 120:
        raise ValueError("派工标题不能超过 120 个字符。")
    return label


def _metadata(route: dict, title: str) -> tuple[str, ...]:
    return route["task"], route["worker"], route["model"], route["effort"], clean_title(title)


@contextmanager
def _transaction():
    path = _database()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Create new files privately even if the caller chooses an existing shared directory.
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS dispatches (
            dispatch_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, task TEXT NOT NULL,
            worker TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL, title TEXT NOT NULL,
            state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        db.execute("""CREATE INDEX IF NOT EXISTS dispatch_workspace_time
                      ON dispatches(workspace, created_at DESC)""")
        yield db


def _insert(db, workspace, metadata, state):
    if state not in STATES:
        raise ValueError(f"未知派工状态 {state}")
    dispatch_id = uuid4().hex
    now = _now()
    db.execute("""INSERT INTO dispatches
                  (dispatch_id,workspace,task,worker,model,effort,title,state,created_at,updated_at)
                  VALUES (?,?,?,?,?,?,?,?,?,?)""",
               (dispatch_id, workspace, *metadata, state, now, now))
    return dispatch_id


def create_dispatch(workspace: Path, route: dict, title: str, state: str) -> str:
    with _transaction() as db:
        return _insert(db, _workspace(workspace), _metadata(route, title), state)


def claim_handoff(workspace: Path, prior_id: str | None, route: dict, title: str) -> str:
    folder = _workspace(workspace)
    metadata = _metadata(route, title)
    with _transaction() as db:
        if isinstance(prior_id, str) and re.fullmatch(r"[0-9a-f]{32}", prior_id):
            claimed = db.execute("""UPDATE dispatches SET state='starting', updated_at=?
                WHERE dispatch_id=? AND workspace=? AND state='handoff_ready'
                AND task=? AND worker=? AND model=? AND effort=? AND title=?""",
                (_now(), prior_id, folder, *metadata))
            if claimed.rowcount:
                return prior_id
        # Old packets, intentional reruns, and concurrent starts each get their own attempt.
        return _insert(db, folder, metadata, "starting")


def update_dispatch(workspace: Path, dispatch_id: str, state: str, *, model=None, effort=None) -> None:
    if state not in STATES:
        raise ValueError(f"未知派工状态 {state}")
    folder = _workspace(workspace)
    with _transaction() as db:
        row = db.execute("SELECT state FROM dispatches WHERE dispatch_id=? AND workspace=?",
                         (dispatch_id, folder)).fetchone()
        if not row:
            raise ValueError("此工作区内没有对应的派工记录。")
        if row[0] in {"failed", "worker_replied"}:
            if state == row[0]:
                return
            raise ValueError("已结束的派工记录无法更改状态。")
        if list(STATES).index(state) < list(STATES).index(row[0]):
            raise ValueError("派工状态不能回退。")
        db.execute("""UPDATE dispatches SET state=?, updated_at=?,
                      model=COALESCE(?,model), effort=COALESCE(?,effort)
                      WHERE dispatch_id=? AND workspace=?""",
                   (state, _now(), model, effort, dispatch_id, folder))


def list_dispatches(workspace: Path, limit: int = 20) -> list[dict]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit < 2**63:
        raise ValueError("limit 必须是有效的正整数。")
    path = _database()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        # A concurrent first writer can briefly hold a newly created, empty database.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatches'").fetchone():
            return []
        rows = db.execute("""SELECT dispatch_id, workspace, title, task, worker, model, effort,
                             state, created_at, updated_at FROM dispatches WHERE workspace=?
                             ORDER BY created_at DESC, rowid DESC LIMIT ?""", (_workspace(workspace), limit))
        return [dict(row) for row in rows]


def status_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="router.py status", description="查看当前工作区的本机派工记录")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--watch", action="store_true", help="每两秒读取一次，有变化时输出；Ctrl+C 结束")
    args = parser.parse_args(argv)
    if args.limit < 1 or args.limit > 2**63 - 1:
        parser.error("--limit 必须是有效的正整数")
    previous = None
    try:
        while True:
            rows = list_dispatches(args.workspace, args.limit)
            if rows != previous:
                if args.json:
                    print(json.dumps({"workspace": _workspace(args.workspace), "dispatches": rows},
                                     ensure_ascii=False), flush=True)
                elif rows:
                    output = []
                    for row in rows:
                        updated = datetime.fromisoformat(row["updated_at"]).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
                        output.append(f"[{STATES[row['state']]}] {row['title']}  ·  {row['worker']} / "
                                      f"{row['model']} / {row['effort']}\n  {updated}  {row['dispatch_id']}")
                    print("\n".join(output), flush=True)
                else:
                    print("此工作区暂无派工记录。", flush=True)
                previous = rows
            if not args.watch:
                return 0
            time.sleep(2)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 1
