"""CLI entrypoint for agent-telemetry."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from .adapters.antigravity import parse_antigravity_transcript
from .adapters.claude import parse_claude_session
from .adapters.codex import parse_codex_rollout
from .config import (
    get_credentials_path,
    get_spool_dir,
    get_state_db_path,
    load_credentials,
    resolve_project_meta,
    save_credentials,
)
from .schema import MetricPoint, TelemetryEvent, build_resource
from .spool import TelemetryStore, flush_spool, write_spool_event


def _normalize_emitted_payload(raw: dict[str, Any], *, cwd: str | None = None) -> TelemetryEvent:
    """Accept either full TelemetryEvent dict or simplified bot/wrapper JSON."""
    if "resource" in raw and "body" in raw and "event_name" in raw:
        return TelemetryEvent.from_dict(raw)

    proj_meta = resolve_project_meta(raw.get("cwd") or cwd)
    project = str(raw.get("project") or proj_meta["project"])
    env = str(raw.get("env") or proj_meta["env"])
    service_name = str(raw.get("service_name") or "bot-worker")
    runtime = str(raw.get("agent_runtime") or raw.get("runtime") or "custom")
    model = raw.get("agent_model") or raw.get("model")
    mode = raw.get("agent_mode") or raw.get("mode")

    resource = build_resource(
        project=project,
        env=env,
        service_name=service_name,
        agent_runtime=runtime,
        agent_model=str(model) if model else None,
        agent_mode=str(mode) if mode else None,
    )

    event_name = str(raw.get("event_name") or "bot.task.lifecycle")
    status = str(raw.get("status") or "ok")
    severity = str(raw.get("severity") or ("ERROR" if status in ("failed", "broken", "timeout") else "INFO"))
    body = dict(raw.get("body") or {k: v for k, v in raw.items() if k not in ("metrics", "resource")})
    attrs = dict(raw.get("attributes") or {})
    for key in ("session_id", "task_id", "worktree_id", "asset", "step", "orchestrator", "bot_name"):
        if key in raw and key not in attrs:
            attrs[key] = raw[key]
    attrs["status"] = status
    attrs["agent.runtime"] = runtime

    metrics: list[MetricPoint] = []
    for m in raw.get("metrics") or []:
        metrics.append(MetricPoint.from_dict(m))

    if not metrics:
        base_labels = {
            "project": project,
            "env": env,
            "service_name": service_name,
            "agent_runtime": runtime,
            "agent_model": str(model or "unknown"),
            "status": status,
            "orchestrator": str(raw.get("orchestrator") or ""),
        }
        metrics.append(
            MetricPoint(
                name="agent_emit_events_total",
                value=1.0,
                kind="counter",
                labels=base_labels,
            )
        )
        if "duration_sec" in raw or "elapsed_sec" in raw:
            dur = float(raw.get("duration_sec") or raw.get("elapsed_sec") or 0.0)
            metrics.append(
                MetricPoint(
                    name="agent_task_duration_seconds",
                    value=dur,
                    kind="gauge",
                    unit="s",
                    labels=base_labels,
                )
            )

    kwargs: dict[str, Any] = {
        "event_name": event_name,
        "resource": resource,
        "body": body,
        "attributes": attrs,
        "metrics": metrics,
        "severity": severity,
    }
    if raw.get("event_id"):
        kwargs["event_id"] = str(raw["event_id"])
    if raw.get("timestamp_ns"):
        kwargs["timestamp_ns"] = int(raw["timestamp_ns"])
    return TelemetryEvent(**kwargs)


def _cmd_emit(args: argparse.Namespace) -> int:
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    elif args.json:
        text = args.json
    else:
        text = sys.stdin.read()

    if not text.strip():
        print(json.dumps({"status": "error", "error": "empty input"}), file=sys.stderr)
        return 1

    raw = json.loads(text)
    ev = _normalize_emitted_payload(raw, cwd=args.cwd)
    sp = write_spool_event(ev)
    out: dict[str, Any] = {"status": "spooled", "event_id": ev.event_id, "spool_file": str(sp)}
    if args.flush:
        out["flush"] = flush_spool()
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _filter_by_time(
    files: list[Path],
    *,
    since_hours: float | None,
    date_str: str | None,
) -> list[Path]:
    if date_str:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        return [
            p
            for p in files
            if datetime.fromtimestamp(p.stat().st_mtime).date() == target_date
        ]
    if since_hours is None:
        return files
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).timestamp()
    return [p for p in files if p.stat().st_mtime >= cutoff_ts]


def _iter_codex_files(
    sessions_dir: Path,
    *,
    since_hours: float | None,
    date_str: str | None,
) -> list[Path]:
    if date_str:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        sub = sessions_dir / f"{dt.year:04d}" / f"{dt.month:02d}" / f"{dt.day:02d}"
        if not sub.is_dir():
            return []
        return sorted(sub.glob("rollout-*.jsonl"))

    all_files = sorted(sessions_dir.rglob("rollout-*.jsonl")) if sessions_dir.is_dir() else []
    return _filter_by_time(all_files, since_hours=since_hours, date_str=None)


def _iter_claude_files(
    projects_dir: Path,
    *,
    since_hours: float | None,
    date_str: str | None,
    include_subagents: bool = False,
) -> list[Path]:
    if not projects_dir.is_dir():
        return []
    candidates = sorted(projects_dir.rglob("*.jsonl"))
    if not include_subagents:
        candidates = [p for p in candidates if p.parent.name != "subagents"]
    return _filter_by_time(candidates, since_hours=since_hours, date_str=date_str)


def _iter_antigravity_files(
    brain_dir: Path,
    *,
    since_hours: float | None,
    date_str: str | None,
) -> list[Path]:
    if not brain_dir.is_dir():
        return []
    candidates: list[Path] = []
    for p in sorted(brain_dir.glob("*/.system_generated/logs/transcript.jsonl")):
        full_p = p.with_name("transcript_full.jsonl")
        candidates.append(full_p if full_p.is_file() else p)
    return _filter_by_time(candidates, since_hours=since_hours, date_str=date_str)


def _resolve_hook_targets(root_dir: Path) -> list[Path]:
    raw_hook = sys.stdin.read().strip()
    if not raw_hook:
        return []
    hook_data = json.loads(raw_hook)
    tp = hook_data.get("transcript_path")
    if tp and Path(tp).is_file():
        return [Path(tp)]
    sid = hook_data.get("session_id")
    if sid and root_dir.is_dir():
        return sorted(root_dir.rglob(f"*{sid}*.jsonl"))
    return []


def _collect_batch(
    runtime: str,
    targets: list[Path],
    parser: Callable[[Path], TelemetryEvent],
    *,
    store: TelemetryStore,
    force: bool,
    skip_predicate: Callable[[TelemetryEvent], str | None] | None = None,
) -> dict[str, Any]:
    collected: list[dict[str, Any]] = []
    skipped_unchanged = 0
    skipped_filtered = 0
    for fp in targets:
        if not fp.is_file():
            continue
        if not force and not store.should_collect_file(fp):
            skipped_unchanged += 1
            continue
        ev = parser(fp)
        if skip_predicate is not None:
            skip_reason = skip_predicate(ev)
            if skip_reason:
                store.record_collected_file(fp, runtime, skip_reason)
                skipped_filtered += 1
                continue
        sp = write_spool_event(ev)
        store.record_collected_file(fp, runtime, ev.attributes.get("schema_status", "ok"))
        collected.append(
            {
                "runtime": runtime,
                "session_id": ev.attributes.get("session_id"),
                "project": ev.resource.get("project"),
                "asset": ev.attributes.get("asset"),
                "step": ev.attributes.get("step"),
                "status": ev.attributes.get("status"),
                "schema_status": ev.attributes.get("schema_status"),
                "spool_file": sp.name,
            }
        )
    return {
        "scanned": len(targets),
        "collected": len(collected),
        "skipped_unchanged": skipped_unchanged,
        "skipped_filtered": skipped_filtered,
        "items": collected,
    }


def _codex_skip_stub(ev: TelemetryEvent) -> str | None:
    if (
        ev.resource.get("agent.model") == "codex-auto-review"
        and ev.body.get("api_roundtrips", 0) == 0
        and ev.body.get("input_tokens", 0) == 0
    ):
        return "review_stub_skipped"
    return None


def _cmd_collect_codex(args: argparse.Namespace) -> int:
    sessions_dir = Path(args.sessions_dir) if args.sessions_dir else (Path.home() / ".codex" / "sessions")
    if args.file:
        targets = [Path(p) for p in args.file]
    elif args.hook_stdin:
        targets = _resolve_hook_targets(sessions_dir)
    else:
        targets = _iter_codex_files(sessions_dir, since_hours=args.since_hours, date_str=args.date)

    store = TelemetryStore()
    try:
        batch = _collect_batch(
            "codex",
            targets,
            parse_codex_rollout,
            store=store,
            force=args.force,
            skip_predicate=None if args.include_review_stubs else _codex_skip_stub,
        )
    finally:
        store.close()

    res: dict[str, Any] = {
        "status": "ok",
        "scanned": batch["scanned"],
        "collected": batch["collected"],
        "skipped_unchanged": batch["skipped_unchanged"],
        "skipped_review_stub": batch["skipped_filtered"],
        "items": batch["items"],
    }
    if args.flush:
        res["flush"] = flush_spool(dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_collect_claude(args: argparse.Namespace) -> int:
    projects_dir = Path(args.projects_dir) if args.projects_dir else (Path.home() / ".claude" / "projects")
    if args.file:
        targets = [Path(p) for p in args.file]
    elif args.hook_stdin:
        targets = _resolve_hook_targets(projects_dir)
    else:
        targets = _iter_claude_files(
            projects_dir,
            since_hours=args.since_hours,
            date_str=args.date,
            include_subagents=args.include_subagents,
        )

    store = TelemetryStore()
    try:
        batch = _collect_batch(
            "claude_code",
            targets,
            parse_claude_session,
            store=store,
            force=args.force,
        )
    finally:
        store.close()

    res: dict[str, Any] = {"status": "ok", **batch}
    if args.flush:
        res["flush"] = flush_spool(dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_collect_antigravity(args: argparse.Namespace) -> int:
    brain_dir = Path(args.brain_dir) if args.brain_dir else (Path.home() / ".gemini" / "antigravity" / "brain")
    if args.file:
        targets = [Path(p) for p in args.file]
    else:
        targets = _iter_antigravity_files(
            brain_dir,
            since_hours=args.since_hours,
            date_str=args.date,
        )

    store = TelemetryStore()
    try:
        batch = _collect_batch(
            "antigravity",
            targets,
            parse_antigravity_transcript,
            store=store,
            force=args.force,
        )
    finally:
        store.close()

    res: dict[str, Any] = {"status": "ok", **batch}
    if args.flush:
        res["flush"] = flush_spool(dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_collect_all(args: argparse.Namespace) -> int:
    runtimes = ["codex", "claude", "antigravity"] if args.runtime == "all" else [args.runtime]
    store = TelemetryStore()
    results_by_runtime: dict[str, Any] = {}
    total_collected = 0
    try:
        for rt in runtimes:
            if rt == "codex":
                sdir = Path(args.codex_dir) if args.codex_dir else (Path.home() / ".codex" / "sessions")
                targets = _iter_codex_files(sdir, since_hours=args.since_hours, date_str=args.date)
                b = _collect_batch(
                    "codex",
                    targets,
                    parse_codex_rollout,
                    store=store,
                    force=args.force,
                    skip_predicate=_codex_skip_stub,
                )
            elif rt == "claude":
                pdir = Path(args.claude_dir) if args.claude_dir else (Path.home() / ".claude" / "projects")
                targets = _iter_claude_files(pdir, since_hours=args.since_hours, date_str=args.date)
                b = _collect_batch(
                    "claude_code",
                    targets,
                    parse_claude_session,
                    store=store,
                    force=args.force,
                )
            else:
                bdir = Path(args.antigravity_dir) if args.antigravity_dir else (Path.home() / ".gemini" / "antigravity" / "brain")
                targets = _iter_antigravity_files(bdir, since_hours=args.since_hours, date_str=args.date)
                b = _collect_batch(
                    "antigravity",
                    targets,
                    parse_antigravity_transcript,
                    store=store,
                    force=args.force,
                )
            results_by_runtime[rt] = b
            total_collected += b["collected"]
    finally:
        store.close()

    out: dict[str, Any] = {
        "status": "ok",
        "collected_total": total_collected,
        "runtimes": results_by_runtime,
    }
    if args.flush:
        out["flush"] = flush_spool(dry_run=args.dry_run)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_flush(args: argparse.Namespace) -> int:
    res = flush_spool(dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_init_config(args: argparse.Namespace) -> int:
    endpoint = args.endpoint or input("Grafana OTLP Endpoint URL (e.g. https://otlp-gateway-prod-ap-northeast-1.grafana.net/otlp): ").strip()
    instance_id = args.instance_id or input("Grafana Instance ID (numeric): ").strip()
    token = args.token or getpass.getpass("Grafana Cloud API Token (hidden): ").strip()

    if not (endpoint and instance_id and token):
        print(json.dumps({"status": "error", "error": "endpoint, instance_id, and token are all required"}), file=sys.stderr)
        return 1

    path = save_credentials(endpoint, instance_id, token)
    print(json.dumps({"status": "saved", "credentials_path": str(path), "instance_id": instance_id}))
    return 0


def _cmd_status(_args: argparse.Namespace) -> int:
    creds = load_credentials()
    sdir = get_spool_dir()
    pending = len([p for p in sdir.glob("*.jsonl") if p.is_file()]) if sdir.is_dir() else 0
    store = TelemetryStore()
    try:
        db_status = store.get_status()
    finally:
        store.close()

    out = {
        "credentials_configured": creds is not None,
        "credentials_path": str(get_credentials_path()),
        "otlp_endpoint": creds.otlp_endpoint if creds else None,
        "instance_id": creds.instance_id if creds else None,
        "spool_dir": str(sdir),
        "pending_spool_files": pending,
        "state_db": str(get_state_db_path()),
        **db_status,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-telemetry", description="Vendor-neutral agent telemetry CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_emit = sub.add_parser("emit", help="Enqueue a generic telemetry event JSON to local spool.")
    p_emit.add_argument("--stdin", action="store_true", help="Read JSON payload from stdin (default).")
    p_emit.add_argument("--file", help="Path to JSON payload file.")
    p_emit.add_argument("--json", help="Inline JSON string.")
    p_emit.add_argument("--cwd", help="Working directory for project metadata resolution.")
    p_emit.add_argument("--flush", action="store_true", help="Flush spool immediately after writing.")
    p_emit.set_defaults(func=_cmd_emit)

    p_codex = sub.add_parser("collect-codex", help="Collect Codex rollout-*.jsonl logs into local spool.")
    p_codex.add_argument("--file", nargs="+", help="Specific rollout-*.jsonl file(s) to collect.")
    p_codex.add_argument("--sessions-dir", help="Override Codex sessions directory.")
    p_codex.add_argument("--date", help="Collect specific JST/folder date YYYY-MM-DD.")
    p_codex.add_argument("--since-hours", type=float, help="Only scan files modified within the last N hours.")
    p_codex.add_argument("--hook-stdin", action="store_true", help="Read Codex hook payload from stdin.")
    p_codex.add_argument("--force", action="store_true", help="Re-collect even if file size/mtime unchanged.")
    p_codex.add_argument("--include-review-stubs", action="store_true", help="Include empty codex-auto-review stubs.")
    p_codex.add_argument("--flush", action="store_true", help="Flush spool after collecting.")
    p_codex.add_argument("--dry-run", action="store_true", help="Print OTLP payload without sending when flushing.")
    p_codex.set_defaults(func=_cmd_collect_codex)

    p_claude = sub.add_parser("collect-claude", help="Collect Claude Code session JSONL logs into local spool.")
    p_claude.add_argument("--file", nargs="+", help="Specific Claude session JSONL file(s) to collect.")
    p_claude.add_argument("--projects-dir", help="Override Claude projects directory.")
    p_claude.add_argument("--date", help="Collect files modified on YYYY-MM-DD.")
    p_claude.add_argument("--since-hours", type=float, help="Only scan files modified within the last N hours.")
    p_claude.add_argument("--hook-stdin", action="store_true", help="Read Claude hook payload from stdin.")
    p_claude.add_argument("--include-subagents", action="store_true", help="Include subagent JSONL files.")
    p_claude.add_argument("--force", action="store_true", help="Re-collect even if file size/mtime unchanged.")
    p_claude.add_argument("--flush", action="store_true", help="Flush spool after collecting.")
    p_claude.add_argument("--dry-run", action="store_true", help="Print OTLP payload without sending when flushing.")
    p_claude.set_defaults(func=_cmd_collect_claude)

    p_agy = sub.add_parser("collect-antigravity", help="Collect Antigravity transcript JSONL logs into local spool.")
    p_agy.add_argument("--file", nargs="+", help="Specific Antigravity transcript JSONL file(s) to collect.")
    p_agy.add_argument("--brain-dir", help="Override Antigravity brain directory.")
    p_agy.add_argument("--date", help="Collect files modified on YYYY-MM-DD.")
    p_agy.add_argument("--since-hours", type=float, help="Only scan files modified within the last N hours.")
    p_agy.add_argument("--force", action="store_true", help="Re-collect even if file size/mtime unchanged.")
    p_agy.add_argument("--flush", action="store_true", help="Flush spool after collecting.")
    p_agy.add_argument("--dry-run", action="store_true", help="Print OTLP payload without sending when flushing.")
    p_agy.set_defaults(func=_cmd_collect_antigravity)

    p_collect = sub.add_parser("collect", help="Collect logs across Codex, Claude Code, and Antigravity.")
    p_collect.add_argument("--runtime", choices=["all", "codex", "claude", "antigravity"], default="all")
    p_collect.add_argument("--codex-dir", help="Override Codex sessions directory.")
    p_collect.add_argument("--claude-dir", help="Override Claude projects directory.")
    p_collect.add_argument("--antigravity-dir", help="Override Antigravity brain directory.")
    p_collect.add_argument("--date", help="Collect files for YYYY-MM-DD.")
    p_collect.add_argument("--since-hours", type=float, help="Only scan files modified within the last N hours.")
    p_collect.add_argument("--force", action="store_true", help="Re-collect even if file size/mtime unchanged.")
    p_collect.add_argument("--flush", action="store_true", help="Flush spool after collecting.")
    p_collect.add_argument("--dry-run", action="store_true", help="Print OTLP payload without sending when flushing.")
    p_collect.set_defaults(func=_cmd_collect_all)

    p_flush = sub.add_parser("flush", help="Send pending spool files to Grafana Cloud OTLP.")
    p_flush.add_argument("--dry-run", action="store_true", help="Build OTLP payloads without sending or deleting.")
    p_flush.set_defaults(func=_cmd_flush)

    p_init = sub.add_parser("init-config", help="Save Grafana Cloud OTLP credentials outside repositories.")
    p_init.add_argument("--endpoint", help="Grafana OTLP Gateway base URL.")
    p_init.add_argument("--instance-id", help="Grafana Cloud Instance ID.")
    p_init.add_argument("--token", help="Grafana Cloud API Token.")
    p_init.set_defaults(func=_cmd_init_config)

    p_status = sub.add_parser("status", help="Show spool queue, credentials, and archived sessions.")
    p_status.set_defaults(func=_cmd_status)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
