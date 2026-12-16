"""Windowless background collector + OTLP flusher for Windows Task Scheduler."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_telemetry.cli import main as cli_main  # noqa: E402
from agent_telemetry.config import get_data_dir  # noqa: E402

MAX_LOG_BYTES = 512 * 1024


def _append_log(log_path: Path, line: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.is_file() and log_path.stat().st_size >= MAX_LOG_BYTES:
        rotated = log_path.with_suffix(".log.1")
        rotated.unlink(missing_ok=True)
        log_path.replace(rotated)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line.rstrip("\n") + "\n")


def run_sync(since_hours: float = 6.0) -> int:
    log_path = get_data_dir() / "sync.log"
    ts = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    buf_out = io.StringIO()
    buf_err = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            rc = cli_main(["collect", "--since-hours", str(since_hours), "--flush"])
        raw_out = buf_out.getvalue().strip()
        summary = json.loads(raw_out) if raw_out else {}
        collected = summary.get("collected_total", 0)
        flush_info = summary.get("flush") or {}
        sent = flush_info.get("sent_events", 0)
        f_status = flush_info.get("status", "-")
        _append_log(log_path, f"{ts} rc={rc} collected={collected} flush_status={f_status} sent={sent}")
        return int(rc)
    except Exception as exc:
        err_tail = buf_err.getvalue().strip()
        msg = f"{ts} error={type(exc).__name__}: {exc}"
        if err_tail:
            msg += f" | stderr={err_tail[:300]}"
        _append_log(log_path, msg)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Background telemetry sync runner.")
    parser.add_argument("--since-hours", type=float, default=6.0)
    args = parser.parse_args()
    return run_sync(since_hours=args.since_hours)


if __name__ == "__main__":
    raise SystemExit(main())
