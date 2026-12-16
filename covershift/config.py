"""Settings from environment variables, checked once at startup, and JSON logging.

COVERSHIFT_MODE        demo (default) or production
COVERSHIFT_DATA        folder for the SQLite files (default ./data)
DATABASE_URL           postgresql://... to keep data in Postgres (e.g. Neon) instead of SQLite files
COVERSHIFT_PASSWORD    coordinator password for the board and API (required in production)
COVERSHIFT_AGENCY     agency name used in HELP and opt-in texts (default CoverShift)
COVERSHIFT_TIMEZONE    agency time zone, e.g. Asia/Kolkata (default)
COVERSHIFT_TICK_SECONDS  how often production checks wave timeouts (default 30)
COVERSHIFT_PUBLIC_URL  public https base URL, used to verify Twilio signatures (required in production)
TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM   real SMS (required in production)
LOG_LEVEL              INFO (default)
"""
from __future__ import annotations

import json
import logging
import os
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    mode: str = "demo"
    agency: str = "CoverShift"
    data_dir: Path = Path("data")
    database_url: str | None = None
    password: str | None = None
    timezone: str = "Asia/Kolkata"
    tick_seconds: int = 30
    public_url: str | None = None
    twilio_sid: str | None = None
    twilio_token: str | None = None
    twilio_from: str | None = None
    log_level: str = "INFO"

    @property
    def demo(self) -> bool:
        return self.mode == "demo"

    def local_now(self) -> datetime:
        """Wall clock time at the agency. Shifts are stored in agency local time."""
        return datetime.now(ZoneInfo(self.timezone)).replace(tzinfo=None, microsecond=0)

    @classmethod
    def from_env(cls, **overrides: object) -> Settings:
        env = os.environ.get
        values: dict = {
            "mode": env("COVERSHIFT_MODE", "demo").lower(),
            "agency": env("COVERSHIFT_AGENCY", "CoverShift"),
            "data_dir": Path(env("COVERSHIFT_DATA", "data")),
            "database_url": env("DATABASE_URL") or None,
            "password": env("COVERSHIFT_PASSWORD") or None,
            "timezone": env("COVERSHIFT_TIMEZONE", "Asia/Kolkata"),
            "tick_seconds": int(env("COVERSHIFT_TICK_SECONDS", "30")),
            "public_url": (env("COVERSHIFT_PUBLIC_URL") or "").rstrip("/") or None,
            "twilio_sid": env("TWILIO_ACCOUNT_SID") or None,
            "twilio_token": env("TWILIO_AUTH_TOKEN") or None,
            "twilio_from": env("TWILIO_FROM") or None,
            "log_level": env("LOG_LEVEL", "INFO").upper(),
        }
        values.update(overrides)
        settings = cls(**values)
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.mode not in ("demo", "production"):
            raise ConfigError("COVERSHIFT_MODE must be demo or production")
        try:
            ZoneInfo(self.timezone)
        except Exception as exc:
            raise ConfigError(f"unknown COVERSHIFT_TIMEZONE {self.timezone!r}") from exc
        if self.tick_seconds < 5:
            raise ConfigError("COVERSHIFT_TICK_SECONDS must be at least 5")
        if self.mode == "production":
            missing = [name for name, value in [
                ("COVERSHIFT_PASSWORD", self.password), ("COVERSHIFT_PUBLIC_URL", self.public_url),
                ("TWILIO_ACCOUNT_SID", self.twilio_sid), ("TWILIO_AUTH_TOKEN", self.twilio_token),
                ("TWILIO_FROM", self.twilio_from)] if not value]
            if missing:
                raise ConfigError("production mode needs " + ", ".join(missing))
            if self.password and len(self.password) < 12:
                raise ConfigError("COVERSHIFT_PASSWORD must be at least 12 characters")


# One JSON object per log line, so logs can be searched in any log tool.
request_id: ContextVar[str] = ContextVar("request_id", default="-")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id.get(),
        }
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("covershift")
    root.handlers[:] = [handler]
    root.setLevel(level)
    root.propagate = False


def log(logger: logging.Logger, level: int, msg: str, **fields: object) -> None:
    logger.log(level, msg, extra={"fields": fields})
