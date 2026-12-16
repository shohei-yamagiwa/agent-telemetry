import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "sync_background.pyw"


def _load_sync_module():
    loader = importlib.machinery.SourceFileLoader("sync_background", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class SyncBackgroundTests(unittest.TestCase):
    def test_run_sync_writes_summary_log_and_rotates(self) -> None:
        mod = _load_sync_module()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            prev = os.environ.get("AGENT_TELEMETRY_DATA_DIR")
            os.environ["AGENT_TELEMETRY_DATA_DIR"] = str(data_dir)
            try:
                def fake_cli(_argv):
                    print(json.dumps({"collected_total": 2, "flush": {"status": "ok", "sent_events": 2}}))
                    return 0

                with mock.patch.object(mod, "cli_main", side_effect=fake_cli):
                    rc = mod.run_sync(since_hours=6.0)
                self.assertEqual(rc, 0)
                log_text = (data_dir / "sync.log").read_text(encoding="utf-8")
                self.assertIn("rc=0 collected=2 flush_status=ok sent=2", log_text)

                def failing_cli(_argv):
                    raise RuntimeError("network down")

                with mock.patch.object(mod, "cli_main", side_effect=failing_cli):
                    rc_err = mod.run_sync(since_hours=6.0)
                self.assertEqual(rc_err, 1)
                log_text2 = (data_dir / "sync.log").read_text(encoding="utf-8")
                self.assertIn("error=RuntimeError: network down", log_text2)
            finally:
                if prev is None:
                    os.environ.pop("AGENT_TELEMETRY_DATA_DIR", None)
                else:
                    os.environ["AGENT_TELEMETRY_DATA_DIR"] = prev


if __name__ == "__main__":
    unittest.main()
