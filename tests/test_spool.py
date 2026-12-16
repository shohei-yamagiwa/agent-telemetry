import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_telemetry.config import Credentials
from agent_telemetry.otlp import OtlpSendError
from agent_telemetry.schema import MetricPoint, TelemetryEvent, build_resource
from agent_telemetry.spool import TelemetryStore, flush_spool, write_spool_event


class SpoolAndFlushTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.spool_dir = self.root / "spool"
        self.db_path = self.root / "state.sqlite"
        self.creds = Credentials(
            otlp_endpoint="https://otlp.example.com/otlp",
            instance_id="999",
            api_token="secret",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_event(self, event_id: str, count: float, ctx: float) -> TelemetryEvent:
        res = build_resource(project="dendrite", agent_runtime="orca_bot")
        return TelemetryEvent(
            event_id=event_id,
            event_name="agent.session.summary",
            timestamp_ns=1700000000_000000000,
            resource=res,
            attributes={"session_id": event_id, "asset": "Flint", "step": "STEP 04", "schema_status": "ok"},
            body={"ctx_mean": ctx, "started_at": "2026-12-16T10:00:00Z"},
            metrics=[
                MetricPoint(name="agent_collect_runs_total", value=count, kind="counter", labels={"project": "dendrite"}),
                MetricPoint(name="agent_session_context_mean_tokens", value=ctx, kind="gauge", labels={"project": "dendrite"}),
            ],
        )

    def test_flush_cumulative_counters_and_dedup(self) -> None:
        sent_calls: list[tuple[str, dict]] = []

        def fake_sender(_creds, path, payload):
            sent_calls.append((path, payload))
            return 200, "{}"

        write_spool_event(self._make_event("s1", 1.0, 50000.0), spool_dir=self.spool_dir)
        res1 = flush_spool(
            spool_dir=self.spool_dir,
            db_path=self.db_path,
            credentials=self.creds,
            sender=fake_sender,
            now_ns=1700000005_000000000,
        )
        self.assertEqual(res1["sent_events"], 1)
        self.assertEqual(len(list(self.spool_dir.glob("*.jsonl"))), 0)

        # Identical event re-queued -> deduped
        write_spool_event(self._make_event("s1", 1.0, 50000.0), spool_dir=self.spool_dir)
        res2 = flush_spool(
            spool_dir=self.spool_dir,
            db_path=self.db_path,
            credentials=self.creds,
            sender=fake_sender,
            now_ns=1700000010_000000000,
        )
        self.assertEqual(res2["sent_events"], 0)
        self.assertEqual(res2["skipped_duplicates"], 1)

        # Updated event with same event_id -> sent, counter advances cumulatively to 2.0
        write_spool_event(self._make_event("s1", 1.0, 62000.0), spool_dir=self.spool_dir)
        res3 = flush_spool(
            spool_dir=self.spool_dir,
            db_path=self.db_path,
            credentials=self.creds,
            sender=fake_sender,
            now_ns=1700000015_000000000,
        )
        self.assertEqual(res3["sent_events"], 1)
        last_metrics = sent_calls[-1][1]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        counter_m = next(m for m in last_metrics if m["name"] == "agent_collect_runs_total")
        self.assertEqual(counter_m["sum"]["dataPoints"][0]["asDouble"], 2.0)

        store = TelemetryStore(self.db_path)
        try:
            st = store.get_status()
            self.assertEqual(st["archived_sessions"], 1)
        finally:
            store.close()

    def test_flush_backfill_clamps_old_logs_and_skips_stale_gauges(self) -> None:
        sent_calls: list[tuple[str, dict]] = []

        def fake_sender(_creds, path, payload):
            sent_calls.append((path, payload))
            return 200, "{}"

        write_spool_event(self._make_event("s-old", 1.0, 75000.0), spool_dir=self.spool_dir)
        six_hours_later = 1700000000_000000000 + 6 * 3600 * 1_000_000_000
        res = flush_spool(
            spool_dir=self.spool_dir,
            db_path=self.db_path,
            credentials=self.creds,
            sender=fake_sender,
            now_ns=six_hours_later,
        )
        self.assertEqual(res["backfilled_logs"], 1)
        self.assertEqual(res["skipped_stale_metrics"], 1)
        self.assertEqual(res["sent_metrics"], 1)

        lr = sent_calls[0][1]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(lr["timeUnixNano"], str(six_hours_later))
        attrs = {a["key"]: a["value"]["stringValue"] for a in lr["attributes"]}
        self.assertEqual(attrs["backfilled"], "true")
        self.assertEqual(attrs["original_timestamp_ns"], "1700000000000000000")

        metrics = sent_calls[1][1]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        self.assertEqual([m["name"] for m in metrics], ["agent_collect_runs_total"])
        self.assertEqual(metrics[0]["sum"]["dataPoints"][0]["timeUnixNano"], str(six_hours_later))

    def test_flush_failure_rolls_back_and_keeps_spool(self) -> None:
        def failing_sender(_creds, path, _payload):
            if path == "v1/metrics":
                raise OtlpSendError("boom")
            return 200, "{}"

        write_spool_event(self._make_event("s2", 1.0, 40000.0), spool_dir=self.spool_dir)
        with self.assertRaises(OtlpSendError):
            flush_spool(
                spool_dir=self.spool_dir,
                db_path=self.db_path,
                credentials=self.creds,
                sender=failing_sender,
                now_ns=1700000005_000000000,
            )

        # Spool file preserved and DB rolled back
        self.assertEqual(len(list(self.spool_dir.glob("*.jsonl"))), 1)
        store = TelemetryStore(self.db_path)
        try:
            self.assertEqual(store.get_status()["sent_events"], 0)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
