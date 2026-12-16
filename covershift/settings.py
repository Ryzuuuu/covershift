"""All configuration comes from environment variables, checked once at startup.

COVERSHIFT_MODE        demo (default) or production
COVERSHIFT_DATA        folder for the SQLite files (default ./data)
COVERSHIFT_PASSWORD    coordinator password for the board and API (required in production)
COVERSHIFT_AGENCY     agency name used in HELP and opt-in texts (default CoverShift)
COVERSHIFT_TIMEZONE    agency time zone, e.g. America/Chicago (default)
COVERSHIFT_TICK_SECONDS  how often production checks wave timeouts (default 30)
COVERSHIFT_PUBLIC_URL  public https base URL, used to verify Twilio signatures (required in production)
TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM   real SMS (required in production)
LOG_LEVEL              INFO (default)
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    mode: str = "demo"
    agency: str = "CoverShift"
    data_dir: Path = Path("data")
    password: str | None = None
    timezone: str = "America/Chicago"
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
            "password": env("COVERSHIFT_PASSWORD") or None,
            "timezone": env("COVERSHIFT_TIMEZONE", "America/Chicago"),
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
