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


if __name__ == "__main__":
    unittest.main()
