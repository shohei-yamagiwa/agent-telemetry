"""Atomic local spool, SQLite WAL state/archive, and idempotent flush."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import Credentials, get_spool_dir, get_state_db_path, load_credentials
from .otlp import build_otlp_logs_payload, build_otlp_metrics_payload, post_otlp_json
from .schema import TelemetryEvent, now_unix_ns

# Grafana Cloud ingestion windows:
# - Loki drops/rejects logs older than its stream/age window on backfill; clamp >2h logs to now while keeping original ended_at in JSON.
# - Mimir rejects metrics older than out_of_order_time_window (err-mimir-sample-timestamp-too-old); skip stale historical gauges >15m and stamp collector counters at flush time.
LOG_BACKFILL_CLAMP_AGE_NS = 2 * 3600 * 1_000_000_000
METRIC_STALE_AGE_NS = 15 * 60 * 1_000_000_000
_COLLECTION_TIME_COUNTERS = frozenset(
    {
        "agent_collect_runs_total",
        "telemetry_schema_errors_total",
        "agent_emit_events_total",
    }
)

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_spool_event(event: TelemetryEvent, spool_dir: Path | None = None) -> Path:
    """Atomically write a single TelemetryEvent to the local spool directory."""
    target_dir = spool_dir or get_spool_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    ts_ms = int(time.time() * 1000)
    fname = f"{ts_ms}_{os.getpid()}_{uuid.uuid4().hex[:8]}.jsonl"
    tmp_path = target_dir / f".{fname}.tmp"
    final_path = target_dir / fname
    line = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
    tmp_path.write_text(line, encoding="utf-8")
    os.replace(tmp_path, final_path)
    return final_path


def write_spool_event_safe(event: TelemetryEvent, spool_dir: Path | None = None) -> Path | None:
    """Fail-open wrapper around write_spool_event for build/tool wrappers."""
    try:
        return write_spool_event(event, spool_dir=spool_dir)
    except Exception:
        return None


@contextmanager
def _flush_lock(lock_path: Path) -> Iterator[bool]:
    """Acquire non-blocking lockfile so parallel runs never race on flush."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    acquired = False
    try:
        fh.seek(0)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
            fh.seek(0)
        if os.name == "nt":
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                fh.seek(0)
                if os.name == "nt":
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


class TelemetryStore:
    """SQLite WAL backing store for idempotency, cumulative counters, and long-term archive."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or get_state_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sent_events (
                event_id TEXT PRIMARY KEY,
                event_name TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                sent_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS metric_counters (
                series_key TEXT PRIMARY KEY,
                start_time_ns INTEGER NOT NULL,
                cumulative_value REAL NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS session_summaries (
                session_id TEXT PRIMARY KEY,
                agent_runtime TEXT NOT NULL,
                project TEXT NOT NULL,
                asset TEXT,
                step TEXT,
                started_at TEXT,
                updated_at TEXT NOT NULL,
                schema_status TEXT NOT NULL,
                summary_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS collected_files (
                file_path TEXT PRIMARY KEY,
                runtime TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                last_collected_at TEXT NOT NULL,
                schema_status TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS codex_files (
                file_path TEXT PRIMARY KEY,
                file_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                last_collected_at TEXT NOT NULL,
                schema_status TEXT NOT NULL
            );
            """
        )
        # Migrate legacy codex_files entries if any exist
        self.conn.execute(
            """
            INSERT OR IGNORE INTO collected_files (
                file_path, runtime, file_size, mtime_ns, last_collected_at, schema_status
            )
            SELECT file_path, 'codex', file_size, mtime_ns, last_collected_at, schema_status
            FROM codex_files
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def is_event_sent(self, event_id: str, payload_hash: str) -> bool:
        row = self.conn.execute(
            "SELECT payload_hash FROM sent_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        return row is not None and row["payload_hash"] == payload_hash

    def mark_event_sent(self, event: TelemetryEvent, payload_hash: str) -> None:
        now = _utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO sent_events (event_id, event_name, payload_hash, sent_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET
                payload_hash = excluded.payload_hash,
                sent_at = excluded.sent_at
            """,
            (event.event_id, event.event_name, payload_hash, now),
        )
        if event.event_name == "agent.session.summary":
            sid = str(event.attributes.get("session_id") or event.body.get("session_id") or event.event_id)
            self.conn.execute(
                """
                INSERT INTO session_summaries (
                    session_id, agent_runtime, project, asset, step,
                    started_at, updated_at, schema_status, summary_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    asset = COALESCE(excluded.asset, session_summaries.asset),
                    step = COALESCE(excluded.step, session_summaries.step),
                    updated_at = excluded.updated_at,
                    schema_status = excluded.schema_status,
                    summary_json = excluded.summary_json
                """,
                (
                    sid,
                    str(event.resource.get("agent.runtime", "unknown")),
                    str(event.resource.get("project", "unknown")),
                    event.attributes.get("asset"),
                    event.attributes.get("step"),
                    event.body.get("started_at"),
                    now,
                    str(event.attributes.get("schema_status", "ok")),
                    json.dumps(event.body, ensure_ascii=False),
                ),
            )

    def advance_counter(
        self,
        resource: dict[str, str],
        metric_name: str,
        labels: dict[str, str],
        delta: float,
        timestamp_ns: int,
    ) -> tuple[float, int]:
        """Add delta to persistent cumulative counter and return (cumulative_value, start_time_ns)."""
        key_obj = {"r": sorted(resource.items()), "n": metric_name, "l": sorted(labels.items())}
        series_key = hashlib.sha256(
            json.dumps(key_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ).hexdigest()
        row = self.conn.execute(
            "SELECT start_time_ns, cumulative_value FROM metric_counters WHERE series_key = ?",
            (series_key,),
        ).fetchone()
        if row is None:
            start_ns = timestamp_ns
            cum_val = float(delta)
        else:
            start_ns = int(row["start_time_ns"])
            cum_val = float(row["cumulative_value"]) + float(delta)

        self.conn.execute(
            """
            INSERT INTO metric_counters (series_key, start_time_ns, cumulative_value, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(series_key) DO UPDATE SET
                cumulative_value = excluded.cumulative_value,
                updated_at = excluded.updated_at
            """,
            (series_key, start_ns, cum_val, _utc_now_iso()),
        )
        return cum_val, start_ns

    def should_collect_file(self, path: Path) -> bool:
        st = path.stat()
        row = self.conn.execute(
            "SELECT file_size, mtime_ns FROM collected_files WHERE file_path = ?",
            (str(path),),
        ).fetchone()
        if row is None:
            return True
        return int(row["file_size"]) != st.st_size or int(row["mtime_ns"]) != st.st_mtime_ns

    def record_collected_file(self, path: Path, runtime: str, schema_status: str) -> None:
        st = path.stat()
        self.conn.execute(
            """
            INSERT INTO collected_files (file_path, runtime, file_size, mtime_ns, last_collected_at, schema_status)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_path) DO UPDATE SET
                runtime = excluded.runtime,
                file_size = excluded.file_size,
                mtime_ns = excluded.mtime_ns,
                last_collected_at = excluded.last_collected_at,
                schema_status = excluded.schema_status
            """,
            (str(path), runtime, st.st_size, st.st_mtime_ns, _utc_now_iso(), schema_status),
        )
        self.conn.commit()

    def should_collect_codex_file(self, path: Path) -> bool:
        return self.should_collect_file(path)

    def record_codex_file(self, path: Path, schema_status: str) -> None:
        self.record_collected_file(path, "codex", schema_status)

    def get_status(self) -> dict[str, Any]:
        sent_count = self.conn.execute("SELECT COUNT(*) FROM sent_events").fetchone()[0]
        session_count = self.conn.execute("SELECT COUNT(*) FROM session_summaries").fetchone()[0]
        degraded_count = self.conn.execute(
            "SELECT COUNT(*) FROM session_summaries WHERE schema_status != 'ok'"
        ).fetchone()[0]
        recent = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT session_id, agent_runtime, project, asset, step, schema_status, updated_at
                FROM session_summaries
                ORDER BY updated_at DESC
                LIMIT 10
                """
            ).fetchall()
        ]
        return {
            "sent_events": sent_count,
            "archived_sessions": session_count,
            "degraded_sessions": degraded_count,
            "recent_sessions": recent,
        }


def _event_hash(ev: TelemetryEvent) -> str:
    canonical = {
        "event_name": ev.event_name,
        "resource": ev.resource,
        "attributes": ev.attributes,
        "body": ev.body,
        "metrics": [m.to_dict() for m in ev.metrics],
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def flush_spool(
    *,
    spool_dir: Path | None = None,
    db_path: Path | None = None,
    credentials: Credentials | None = None,
    dry_run: bool = False,
    sender: Callable[[Credentials, str, dict[str, Any]], tuple[int, str]] = post_otlp_json,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Flush queued spool files to Grafana Cloud OTLP in batches."""
    sdir = spool_dir or get_spool_dir()
    dbp = db_path or get_state_db_path()
    lock_file = dbp.parent / "flush.lock"
    flush_ts_ns = int(now_ns if now_ns is not None else now_unix_ns())

    with _flush_lock(lock_file) as acquired:
        if not acquired:
            return {"status": "locked", "flushed_files": 0, "sent_events": 0, "skipped_duplicates": 0}

        if not sdir.is_dir():
            return {"status": "empty", "flushed_files": 0, "sent_events": 0, "skipped_duplicates": 0}

        files = sorted(p for p in sdir.glob("*.jsonl") if p.is_file() and not p.name.startswith("."))
        if not files:
            return {"status": "empty", "flushed_files": 0, "sent_events": 0, "skipped_duplicates": 0}

        creds = credentials if credentials is not None else load_credentials()
        if creds is None and not dry_run:
            return {
                "status": "no_credentials",
                "pending_files": len(files),
                "flushed_files": 0,
                "sent_events": 0,
                "skipped_duplicates": 0,
            }

        store = TelemetryStore(dbp)
        try:
            events_with_files: list[tuple[Path, TelemetryEvent, str]] = []
            corrupt_files = 0
            skipped_dups = 0
            files_to_remove: list[Path] = []

            for fp in files:
                try:
                    raw_lines = [ln for ln in fp.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    parsed_any = False
                    for ln in raw_lines:
                        ev = TelemetryEvent.from_dict(json.loads(ln))
                        h = _event_hash(ev)
                        if store.is_event_sent(ev.event_id, h):
                            skipped_dups += 1
                        else:
                            events_with_files.append((fp, ev, h))
                        parsed_any = True
                    if parsed_any or not raw_lines:
                        files_to_remove.append(fp)
                except Exception:
                    corrupt_files += 1

            events = [ev for _, ev, _ in events_with_files]
            if not events:
                if not dry_run:
                    for fp in files_to_remove:
                        fp.unlink(missing_ok=True)
                return {
                    "status": "ok",
                    "flushed_files": len(files_to_remove),
                    "sent_events": 0,
                    "skipped_duplicates": skipped_dups,
                    "corrupt_files": corrupt_files,
                }

            events_sorted = sorted(events, key=lambda e: e.timestamp_ns)
            logs_events: list[TelemetryEvent] = []
            backfilled_logs = 0
            for ev in events_sorted:
                if flush_ts_ns - ev.timestamp_ns > LOG_BACKFILL_CLAMP_AGE_NS:
                    backfilled_logs += 1
                    attrs = dict(ev.attributes)
                    attrs["backfilled"] = "true"
                    attrs["original_timestamp_ns"] = str(ev.timestamp_ns)
                    logs_events.append(
                        dataclasses.replace(
                            ev,
                            timestamp_ns=flush_ts_ns,
                            attributes=attrs,
                        )
                    )
                else:
                    logs_events.append(ev)

            logs_payload = build_otlp_logs_payload(logs_events, observed_time_ns=flush_ts_ns)

            metric_entries: list[dict[str, Any]] = []
            skipped_stale_metrics = 0
            for ev in events_sorted:
                for mp in ev.metrics:
                    raw_ts_ns = mp.timestamp_ns or ev.timestamp_ns
                    is_collection_counter = mp.name in _COLLECTION_TIME_COUNTERS and mp.kind == "counter"
                    if is_collection_counter:
                        ts_ns = flush_ts_ns if (flush_ts_ns - raw_ts_ns > METRIC_STALE_AGE_NS) else raw_ts_ns
                    else:
                        if flush_ts_ns - raw_ts_ns > METRIC_STALE_AGE_NS:
                            skipped_stale_metrics += 1
                            continue
                        ts_ns = raw_ts_ns

                    if mp.kind == "counter":
                        if dry_run:
                            val, start_ns = mp.value, ts_ns
                        else:
                            val, start_ns = store.advance_counter(
                                ev.resource, mp.name, mp.labels, mp.value, ts_ns
                            )
                        metric_entries.append(
                            {
                                "resource": ev.resource,
                                "name": mp.name,
                                "kind": "counter",
                                "unit": mp.unit,
                                "value": val,
                                "labels": mp.labels,
                                "timestamp_ns": ts_ns,
                                "start_time_ns": start_ns,
                            }
                        )
                    else:
                        metric_entries.append(
                            {
                                "resource": ev.resource,
                                "name": mp.name,
                                "kind": "gauge",
                                "unit": mp.unit,
                                "value": mp.value,
                                "labels": mp.labels,
                                "timestamp_ns": ts_ns,
                            }
                        )

            metrics_payload = build_otlp_metrics_payload(metric_entries) if metric_entries else None

            if dry_run:
                return {
                    "status": "dry_run",
                    "pending_files": len(files),
                    "would_send_events": len(events),
                    "backfilled_logs": backfilled_logs,
                    "skipped_stale_metrics": skipped_stale_metrics,
                    "skipped_duplicates": skipped_dups,
                    "corrupt_files": corrupt_files,
                    "logs_payload": logs_payload,
                    "metrics_payload": metrics_payload,
                }

            assert creds is not None
            try:
                sender(creds, "v1/logs", logs_payload)
                if metrics_payload is not None:
                    sender(creds, "v1/metrics", metrics_payload)

                for _, ev, h in events_with_files:
                    store.mark_event_sent(ev, h)
                store.conn.commit()
            except Exception:
                store.conn.rollback()
                raise

            for fp in files_to_remove:
                fp.unlink(missing_ok=True)

            return {
                "status": "ok",
                "flushed_files": len(files_to_remove),
                "sent_events": len(events),
                "sent_metrics": len(metric_entries),
                "backfilled_logs": backfilled_logs,
                "skipped_stale_metrics": skipped_stale_metrics,
                "skipped_duplicates": skipped_dups,
                "corrupt_files": corrupt_files,
            }
        finally:
            store.close()
