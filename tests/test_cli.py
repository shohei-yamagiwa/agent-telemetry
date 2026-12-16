import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo_root = Path(__file__).resolve().parents[1]
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(self.repo_root / "src")
        self.env["AGENT_TELEMETRY_DATA_DIR"] = str(self.root / "data")
        self.env["AGENT_TELEMETRY_CONFIG_DIR"] = str(self.root / "cfg")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(self, args: list[str], *, stdin_text: str | None = None) -> dict:
        proc = subprocess.run(
            [sys.executable, "-m", "agent_telemetry", *args],
            input=stdin_text,
            text=True,
            capture_output=True,
            env=self.env,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_emit_bot_event_and_dry_run_flush(self) -> None:
        payload = {
            "event_name": "bot.task.lifecycle",
            "project": "dendrite",
            "agent_runtime": "grok_bot",
            "agent_model": "grok-4",
            "orchestrator": "orca",
            "task_id": "T-42",
            "status": "ok",
            "duration_sec": 18.4,
        }
        res_emit = self._run_cli(["emit", "--stdin"], stdin_text=json.dumps(payload))
        self.assertEqual(res_emit["status"], "spooled")

        res_flush = self._run_cli(["flush", "--dry-run"])
        self.assertEqual(res_flush["status"], "dry_run")
        self.assertEqual(res_flush["would_send_events"], 1)
        lr = res_flush["logs_payload"]["resourceLogs"][0]
        res_attrs = {a["key"]: a["value"]["stringValue"] for a in lr["resource"]["attributes"]}
        self.assertEqual(res_attrs["agent.runtime"], "grok_bot")
        self.assertEqual(res_attrs["project"], "dendrite")

        res_status = self._run_cli(["status"])
        self.assertEqual(res_status["pending_spool_files"], 1)

    def test_unified_collect_across_runtimes(self) -> None:
        codex_dir = self.root / "codex"
        claude_dir = self.root / "claude" / "D--dendrite"
        agy_dir = self.root / "agy" / "conv-1" / ".system_generated" / "logs"
        codex_dir.mkdir(parents=True)
        claude_dir.mkdir(parents=True)
        agy_dir.mkdir(parents=True)

        (codex_dir / "rollout-1.jsonl").write_text(
            json.dumps({"timestamp": "2026-12-16T10:00:00Z", "type": "session_meta", "payload": {"id": "cx-1", "cwd": "D:\\dendrite"}})
            + "\n"
            + json.dumps({"timestamp": "2026-12-16T10:00:01Z", "type": "turn_context", "payload": {"model": "gpt-6.3-astra"}})
            + "\n"
            + json.dumps({"timestamp": "2026-12-16T10:00:02Z", "type": "token_usage_record", "payload": {"usage": {"input_tokens": 1000, "cached_input_tokens": 500, "output_tokens": 50}}})
            + "\n"
            + json.dumps({"timestamp": "2026-12-16T10:00:03Z", "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": 1.0}}}})
            + "\n",
            encoding="utf-8",
        )
        (claude_dir / "cl-1.jsonl").write_text(
            json.dumps({"type": "relocated", "relocatedCwd": "D:\\dendrite", "sessionId": "cl-1"})
            + "\n"
            + json.dumps({"type": "assistant", "timestamp": "2026-12-16T10:00:01Z", "message": {"id": "m1", "model": "claude-opus-5-5", "usage": {"input_tokens": 10, "cache_read_input_tokens": 500, "output_tokens": 20}, "content": []}})
            + "\n",
            encoding="utf-8",
        )
        (agy_dir / "transcript.jsonl").write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-16T10:00:00Z", "content": "hi"})
            + "\n"
            + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-16T10:00:05Z", "model": "gemini-4-hydrogen-high", "input_tokens": 100, "cache_read_tokens": 900, "output_tokens": 30})
            + "\n",
            encoding="utf-8",
        )

        res = self._run_cli(
            [
                "collect",
                "--codex-dir",
                str(codex_dir),
                "--claude-dir",
                str(self.root / "claude"),
                "--antigravity-dir",
                str(self.root / "agy"),
                "--flush",
                "--dry-run",
            ]
        )
        self.assertEqual(res["collected_total"], 3)
        self.assertEqual(res["flush"]["would_send_events"], 3)


if __name__ == "__main__":
    unittest.main()
