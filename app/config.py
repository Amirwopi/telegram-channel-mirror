"""Zero-.env configuration with sensible defaults and optional CLI/container overrides."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def _env_str(name: str, default: str) -> str:
    return os.getenv(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be an integer") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class AppConfig:
    """Minimal infrastructure configuration. All app/Telegram/channel settings live in SQLite."""

    data_dir: Path
    db_path: Path
    session_path: str
    secret_key: str

    # Web server
    web_host: str
    web_port: int
    web_cookie_secure: bool
    web_session_ttl_hours: int
    web_trust_proxy: bool

    # Initial runtime defaults (all editable inside the web panel)
    min_interval_seconds: float
    max_messages_per_minute: int
    track_interval_seconds: int
    auto_start_mirror: bool
    log_level: str


def _load_or_create_secret_key(data_dir: Path, env_secret: str) -> str:
    """Return secret key or persist a generated high-entropy key inside data_dir."""
    if env_secret:
        return env_secret

    key_file = data_dir / ".secret_key"
    if key_file.exists():
        stored = key_file.read_text(encoding="utf-8").strip()
        if len(stored) >= 32:
            return stored

    generated = secrets.token_urlsafe(48)
    data_dir.mkdir(parents=True, exist_ok=True)
    key_file.write_text(generated, encoding="utf-8")
    try:
        os.chmod(key_file, 0o600)
    except OSError:
        pass
    return generated


def load_config(
    data_dir_override: Optional[str] = None,
    host_override: Optional[str] = None,
    port_override: Optional[int] = None,
) -> AppConfig:
    """Build zero-config AppConfig without requiring any .env file."""
    data_dir = Path(data_dir_override or _env_str("DATA_DIR", "./data")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    db_path = data_dir / "mirror.sqlite3"
    session_path = str(data_dir / "telegram_user")

    web_port = port_override if port_override is not None else _env_int("WEB_PORT", 8080)
    if not (1 <= web_port <= 65535):
        raise RuntimeError("Web port must be between 1 and 65535")

    session_ttl_hours = max(1, _env_int("WEB_SESSION_TTL_HOURS", 168))
    secret_key = _load_or_create_secret_key(data_dir, _env_str("WEB_SECRET_KEY", ""))

    return AppConfig(
        data_dir=data_dir,
        db_path=db_path,
        session_path=session_path,
        secret_key=secret_key,
        web_host=host_override or _env_str("WEB_HOST", "0.0.0.0"),
        web_port=web_port,
        web_cookie_secure=_env_bool("WEB_COOKIE_SECURE", False),
        web_session_ttl_hours=session_ttl_hours,
        web_trust_proxy=_env_bool("WEB_TRUST_PROXY", False),
        min_interval_seconds=3.0,
        max_messages_per_minute=20,
        track_interval_seconds=45,
        auto_start_mirror=True,
        log_level=_env_str("LOG_LEVEL", "INFO").upper(),
    )
