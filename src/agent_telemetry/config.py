"""Configuration, credentials, and project metadata discovery."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def get_config_dir() -> Path:
    override = os.environ.get("AGENT_TELEMETRY_CONFIG_DIR")
    if override:
        return Path(override)
    return Path.home() / ".config" / "agent-telemetry"


def get_data_dir() -> Path:
    override = os.environ.get("AGENT_TELEMETRY_DATA_DIR")
    if override:
        return Path(override)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "agent-telemetry"
    return Path.home() / ".local" / "share" / "agent-telemetry"


def get_spool_dir() -> Path:
    return get_data_dir() / "spool"


def get_state_db_path() -> Path:
    return get_data_dir() / "state.sqlite"


def get_credentials_path() -> Path:
    return get_config_dir() / "credentials.json"


def normalize_otlp_base_url(url: str) -> str:
    """Normalize base OTLP gateway URL (strip trailing slash or signal suffix)."""
    cleaned = url.strip().rstrip("/")
    for suffix in ("/v1/logs", "/v1/metrics", "/v1/traces"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    return cleaned.rstrip("/")


@dataclass(frozen=True)
class Credentials:
    otlp_endpoint: str
    instance_id: str
    api_token: str
    timeout_sec: float = 5.0
    use_gzip: bool = True


def load_credentials() -> Credentials | None:
    """Load OTLP credentials from environment variables or credentials.json."""
    endpoint = os.environ.get("AGENT_TELEMETRY_OTLP_ENDPOINT") or os.environ.get("GRAFANA_OTLP_ENDPOINT")
    instance_id = os.environ.get("AGENT_TELEMETRY_INSTANCE_ID") or os.environ.get("GRAFANA_INSTANCE_ID")
    token = os.environ.get("AGENT_TELEMETRY_API_TOKEN") or os.environ.get("GRAFANA_OTLP_TOKEN")

    if endpoint and instance_id and token:
        return Credentials(
            otlp_endpoint=normalize_otlp_base_url(endpoint),
            instance_id=str(instance_id).strip(),
            api_token=str(token).strip(),
        )

    cred_path = get_credentials_path()
    if not cred_path.is_file():
        return None

    data = json.loads(cred_path.read_text(encoding="utf-8"))
    ep = data.get("otlp_endpoint", "")
    iid = data.get("instance_id", "")
    tok = data.get("api_token", "")
    if not (ep and iid and tok):
        return None
    return Credentials(
        otlp_endpoint=normalize_otlp_base_url(str(ep)),
        instance_id=str(iid).strip(),
        api_token=str(tok).strip(),
        timeout_sec=float(data.get("timeout_sec", 5.0)),
        use_gzip=bool(data.get("use_gzip", True)),
    )


def save_credentials(
    otlp_endpoint: str,
    instance_id: str,
    api_token: str,
    *,
    timeout_sec: float = 5.0,
    use_gzip: bool = True,
) -> Path:
    cred_path = get_credentials_path()
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "otlp_endpoint": normalize_otlp_base_url(otlp_endpoint),
        "instance_id": str(instance_id).strip(),
        "api_token": str(api_token).strip(),
        "timeout_sec": float(timeout_sec),
        "use_gzip": bool(use_gzip),
    }
    cred_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return cred_path


def resolve_project_meta(cwd: str | Path | None = None) -> dict[str, str]:
    """Walk upward from cwd for .telemetry.json; fall back to folder name."""
    start = Path(cwd).resolve() if cwd else Path.cwd().resolve()
    if start.is_file():
        start = start.parent

    for parent in (start, *start.parents):
        cfg = parent / ".telemetry.json"
        if cfg.is_file():
            try:
                raw: dict[str, Any] = json.loads(cfg.read_text(encoding="utf-8"))
                return {
                    "project": str(raw.get("project") or parent.name).lower(),
                    "env": str(raw.get("env") or "dev").lower(),
                }
            except Exception:
                break

    # Walk for git/lore root as fallback project name
    for parent in (start, *start.parents):
        if (parent / ".git").exists() or (parent / ".lore").exists():
            return {"project": parent.name.lower(), "env": "dev"}

    return {"project": start.name.lower() or "unknown", "env": "dev"}
