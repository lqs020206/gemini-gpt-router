"""Dispatch visibility across router, worker and status entry points, offline."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import dispatch_log
import native_handoff
import router


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.state = base / "state"
        self.workspace = base / "项目"
        self.workspace.mkdir()
        self.other = base / "其他项目"
        self.other.mkdir()
        isolated = patch.dict(os.environ, {
            "GEMINI_GPT_ROUTER_STATE_DIR": str(self.state),
            "GEMINI_ROUTER_NATIVE_CHILD": "",
            "GEMINI_ROUTER_CODEX_CHILD": "",
        })
        isolated.start()
        self.addCleanup(isolated.stop)
        guard = patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process"))
        guard.start()
        self.addCleanup(guard.stop)
        self.config = base / "config.json"
        self.config.write_text('{"schema_version": 1}', encoding="utf-8")
        self.brief = base / "private-filename-canary.md"
        self.brief.write_text("private-body-canary", encoding="utf-8")
        self.live = ("--workspace", str(self.workspace), "--brief", str(self.brief), "--run")

    def cli(self, module, *args, expected=0):
        argv = [module.__name__, *args]
        if args[0] != "status":
            argv.extend(["--config", str(self.config)])
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(stderr):
            result = module.main()
        self.assertEqual(result, expected, stdout.getvalue() + stderr.getvalue())
        return json.loads((stderr if expected else stdout).getvalue())

    def status(self, *args):
        return self.cli(router, "status", "--workspace", str(self.workspace), "--json", *args)["dispatches"]

    def native_packet(self, title="复核计算方法"):
        return self.cli(router, "review", *self.live, "--title", title)

    def test_preview_and_status_do_not_create_history(self):
        self.assertEqual(self.status(), [])
        result = self.cli(router, "implement", "--workspace", str(self.workspace), "--title", "只看路线")
        self.assertEqual(result["status"], "preview")
        self.assertNotIn("dispatch_id", result)
        self.assertEqual(self.status(), [])
        self.assertFalse(self.state.exists())

    def test_status_title_default_workspace_and_limit(self):
        first = self.cli(router, "review", *self.live)
        self.assertEqual(first["title"], dispatch_log.default_title("review"))
        latest = self.native_packet("  新审查任务  ")
        self.assertEqual(latest["title"], "新审查任务")
        self.cli(router, "review", "--workspace", str(self.other), "--brief", str(self.brief),
                 "--run", "--title", "另一项")
        rows = self.status("--limit", "1")
        self.assertEqual([(r["dispatch_id"], r["state"]) for r in rows], [(latest["dispatch_id"], "handoff_ready")])
        self.assertEqual(len(self.status()), 2)
        self.assertEqual([r["title"] for r in dispatch_log.list_dispatches(self.other)], ["另一项"])
        for title in (" ", "broken\nline", "override\u202e", "x" * 121):
            with self.subTest(title=repr(title)), self.assertRaises(ValueError):
                dispatch_log.clean_title(title)

    def test_codex_start_and_final_reply_visible_without_recording_contents(self):
        stages = []

        def worker(prompt, *, on_started, **kwargs):
            self.assertIn("private-body-canary", prompt)
            stages.append(self.status()[0])
            on_started()
            stages.append(self.status()[0])
            return "private-answer-canary"

        with patch.object(router, "run_codex", side_effect=worker):
            result = self.cli(router, "implement", *self.live, "--title", "核对指标",
                              "--failed-check", "private-failure-canary")
        stages.extend(self.status())
        self.assertEqual([r["state"] for r in stages], ["starting", "running", "worker_replied"])
        self.assertEqual({r["dispatch_id"] for r in stages}, {result["dispatch_id"]})
        self.assertEqual(stages[-1]["title"], "核对指标")
        self.assertEqual(result["reply"], "private-answer-canary")
        disk = b"".join(p.read_bytes() for p in self.state.rglob("*") if p.is_file())
        for private in (b"private-body-canary", b"private-answer-canary", b"private-filename-canary", b"private-failure-canary"):
            self.assertNotIn(private, disk)

    def test_error_receipt_matches_failed_row_and_does_not_store_error_text(self):
        with patch.object(router, "run_codex", side_effect=RuntimeError("private-error-canary")) as worker:
            receipt = self.cli(router, "review", "--worker", "gpt", *self.live,
                               "--title", "检查失败记录", expected=1)
        worker.assert_called_once()
        row, = self.status()
        self.assertEqual((receipt["status"], row["state"]), ("error", "failed"))
        self.assertEqual((row["dispatch_id"], row["title"]), (receipt["dispatch_id"], receipt["title"]))
        self.assertNotIn("private-error-canary", str(row))
        with self.assertRaises(ValueError):
            dispatch_log.update_dispatch(self.workspace, row["dispatch_id"], "running")

    def test_unavailable_database_preserves_codex_reply_with_warning(self):
        self.state.write_text("directory creation must fail", encoding="utf-8")
        with patch.object(router, "run_codex", return_value="完整回执") as worker:
            receipt = self.cli(router, "implement", *self.live, "--title", "核验结果")
        worker.assert_called_once()
        self.assertEqual((receipt["status"], receipt["reply"]), ("worker_replied", "完整回执"))
        self.assertTrue(receipt["history_warning"])
        self.assertTrue(receipt["dispatch_id"])

    def test_native_final_state_write_error_cannot_relaunch_worker(self):
        path = self.workspace / "handoff.json"
        packet = self.cli(router, "review", *self.live, "--output", str(path))
        update = dispatch_log.update_dispatch

        def fail_on_final(workspace, dispatch_id, state, **metadata):
            if state == "worker_replied":
                raise sqlite3.OperationalError("mock read-only database")
            return update(workspace, dispatch_id, state, **metadata)

        def worker(packet, override, executable, *, on_launch):
            on_launch("test-sonnet-medium", "medium")
            return {"status": "worker_replied", "reply": "复核完成", "model": "test-sonnet-medium", "effort": "medium"}

        with patch.object(dispatch_log, "update_dispatch", side_effect=fail_on_final), \
             patch.object(native_handoff, "run_handoff", side_effect=worker) as run:
            receipt = self.cli(native_handoff, "--handoff", str(path))
        run.assert_called_once()
        self.assertEqual(receipt["dispatch_id"], packet["dispatch_id"])
        self.assertTrue(receipt["history_warning"])
        self.assertEqual((receipt["status"], receipt["reply"]), ("worker_replied", "复核完成"))
        self.assertEqual(self.status()[0]["state"], "running")

    def test_concurrent_claims_and_new_attempts_preserve_original_record(self):
        packet = self.native_packet()
        original = packet["dispatch_id"]
        barrier = threading.Barrier(4)

        def claim():
            barrier.wait(timeout=10)
            return dispatch_log.claim_handoff(self.workspace, original, packet, packet["title"])

        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(claim) for _ in range(4)]
            attempts = [job.result(timeout=20) for job in jobs]
        self.assertEqual(attempts.count(original), 1)
        self.assertEqual(len(set(attempts)), 4)
        dispatch_log.update_dispatch(self.workspace, original, "failed")
        retry = dispatch_log.claim_handoff(self.workspace, original, packet, packet["title"])
        self.assertNotIn(retry, attempts)
        states = {r["dispatch_id"]: r["state"] for r in self.status()}
        self.assertEqual((states[original], states[retry]), ("failed", "starting"))
        foreign = dispatch_log.claim_handoff(self.other, original, packet, packet["title"])
        self.assertNotIn(foreign, states)
        with self.assertRaises(ValueError):
            dispatch_log.update_dispatch(self.workspace, foreign, "running")

    def test_native_completion_correlates_packet_fixes_actual_model_and_accepts_legacy(self):
        packet = self.native_packet()
        path = self.workspace / "handoff.json"
        selected = "test-sonnet-medium"

        def worker(current, override, executable, *, on_launch):
            self.assertEqual(current["brief"], "private-body-canary")
            self.assertEqual(override, selected)
            on_launch(selected, "medium")
            row = self.status()[0]
            self.assertEqual((row["state"], row["model"], row["effort"]), ("running", selected, "medium"))
            return {"status": "worker_replied", "model": selected, "effort": "medium", "reply": "收到"}

        ids = []
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    packet.pop("dispatch_id")
                    packet.pop("title")
                path.write_text(json.dumps(packet), encoding="utf-8")
                with patch.object(native_handoff, "run_handoff", side_effect=worker):
                    reply = self.cli(native_handoff, "--handoff", str(path), "--model", selected)
                ids.append(reply["dispatch_id"])
                row = self.status()[0]
                self.assertEqual(row["dispatch_id"], reply["dispatch_id"])
                self.assertEqual(row["title"], reply["title"])
                self.assertEqual((row["state"], row["model"], row["effort"]), ("worker_replied", selected, "medium"))
                if not legacy:
                    self.assertEqual(reply["dispatch_id"], packet["dispatch_id"])
        self.assertNotEqual(*ids)
        self.assertEqual(len(self.status()), 2)

    def test_native_failure_preserves_model_identity_and_dispatch_id(self):
        path = self.workspace / "to-review.json"
        packet = self.cli(router, "review", *self.live, "--title", "权限对照复核", "--output", str(path))

        def fail_after_launch(current, override, executable, *, on_launch):
            on_launch("test-sonnet-medium", "medium")
            raise RuntimeError("mock provider stopped")

        with patch.object(native_handoff, "run_handoff", side_effect=fail_after_launch) as worker:
            error = self.cli(native_handoff, "--handoff", str(path), expected=1)
        worker.assert_called_once()
        row, = self.status()
        for result in (row, error):
            self.assertEqual(result["dispatch_id"], packet["dispatch_id"])
            self.assertEqual((result["title"], result["model"], result["effort"]),
                             (packet["title"], "test-sonnet-medium", "medium"))
        self.assertEqual((error["status"], row["state"]), ("error", "failed"))

    def test_watch_prints_only_changed_snapshots(self):
        packet = self.native_packet()
        count = 0

        def tick(seconds):
            nonlocal count
            count += 1
            if count == 2:
                dispatch_log.update_dispatch(self.workspace, packet["dispatch_id"], "starting")
            if count == 3:
                raise KeyboardInterrupt

        stdout = io.StringIO()
        with patch.object(dispatch_log.time, "sleep", side_effect=tick), redirect_stdout(stdout):
            code = dispatch_log.status_main(["--workspace", str(self.workspace), "--json", "--watch"])
        self.assertEqual(code, 0)
        states = [json.loads(line)["dispatches"][0]["state"] for line in stdout.getvalue().splitlines()]
        self.assertEqual(states, ["handoff_ready", "starting"])


if __name__ == "__main__":
    unittest.main()
