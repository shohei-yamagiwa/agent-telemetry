# agent-telemetry

Vendor-neutral, zero-dependency telemetry spool, SQLite archive, and OTLP/HTTP sender for AI coding agents and build pipelines.

## Features

- **Push-first & Zero-Blocking**: Callers (`emit` CLI, build wrappers, autonomous bots) write atomically to a local spool (`<1ms`, Fail-Open).
- **Stateless Adapters + Fail-Loud Schema Health**: E.g. `collect-codex` never gates emission on completion events; missing upstream fields emit `schema_status="degraded"` / `"broken"` + `telemetry_schema_errors_total`.
- **Grafana Cloud Free Tier Friendly**:
  - Strict Prometheus metric label allowlist (`ALLOWED_METRIC_LABELS`) prevents 10k-series blowup.
  - Persistent cumulative counters + gauges in `state.sqlite` (Grafana Mimir compatible `aggregationTemporality = 2`).
  - Permanent local SQLite archive (`session_summaries`) beyond Grafana Cloud Free's 14-day retention.

## Quick Start

```powershell
# 1. Configure Grafana Cloud credentials (stored in %USERPROFILE%\.config\agent-telemetry\credentials.json)
D:\agent-telemetry\agent-telemetry.cmd init-config

# 2. Collect Codex, Claude Code, and Antigravity sessions (dry-run flush first)
D:\agent-telemetry\agent-telemetry.cmd collect --since-hours 24 --flush --dry-run

# Or target a single runtime:
D:\agent-telemetry\agent-telemetry.cmd collect-codex --date 2026-12-16 --flush --dry-run
D:\agent-telemetry\agent-telemetry.cmd collect-claude --since-hours 24 --flush --dry-run
D:\agent-telemetry\agent-telemetry.cmd collect-antigravity --since-hours 24 --flush --dry-run

# 3. Emit custom bot / wrapper event from JSON
echo {"event_name":"bot.task.lifecycle","project":"dendrite","agent_runtime":"orca_bot","status":"ok","duration_sec":12.3} | D:\agent-telemetry\agent-telemetry.cmd emit --stdin --flush

# 4. Check status
D:\agent-telemetry\agent-telemetry.cmd status
```

## Periodic Background Sync (Windows Task Scheduler)

Runs silently via `pythonw.exe` every 10 minutes without opening a console window, logging to `%LOCALAPPDATA%\agent-telemetry\sync.log`:

```powershell
# Register task (AgentTelemetrySync, 10-minute interval, 6h lookback)
powershell -ExecutionPolicy Bypass -File D:\agent-telemetry\scripts\install_scheduled_task.ps1

# Remove task
powershell -ExecutionPolicy Bypass -File D:\agent-telemetry\scripts\uninstall_scheduled_task.ps1
```
