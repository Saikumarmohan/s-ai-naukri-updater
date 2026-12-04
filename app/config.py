import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any
from pydantic import BaseModel

_default_data = str(Path(__file__).resolve().parent.parent / "data") if sys.platform == "win32" else "/data"
DATA_DIR = Path(os.getenv("DATA_DIR", _default_data))
RESUMES_DIR = DATA_DIR / "resumes"
SCREENSHOTS_DIR = DATA_DIR / "screenshots"
SETTINGS_FILE = DATA_DIR / "settings.json"
HISTORY_FILE = DATA_DIR / "history.json"
STORAGE_STATE_FILE = DATA_DIR / "storage_state.json"
LATEST_SCREENSHOT = SCREENSHOTS_DIR / "latest.png"

APP_USERNAME = os.getenv("APP_USERNAME", "admin")
APP_PASSWORD = os.getenv("APP_PASSWORD", "changeme")
DISABLE_AUTH = os.getenv("DISABLE_AUTH", "true").lower() in ("1", "true", "yes")
SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_hex(32)
TIMEZONE = os.getenv("TZ", "Asia/Kolkata")
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://naukri.lan")


class AppSettings(BaseModel):
    enabled: bool = False
    schedule_time: str = "09:05"  # HH:MM (24h)
    jitter_minutes: int = 15
    notify_on_success: bool = False
    active_resume_filename: str | None = None
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_pass: str = ""
    alert_email_to: str = ""
    last_auth_status: str = "unknown"  # valid | expired | unknown
    last_auth_checked_at: str | None = None
    last_profile_name: str | None = None


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RESUMES_DIR.mkdir(parents=True, exist_ok=True)
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)


def load_settings() -> AppSettings:
    ensure_dirs()
    defaults = AppSettings(
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
        smtp_host=os.getenv("SMTP_HOST", ""),
        smtp_port=int(os.getenv("SMTP_PORT", "587") or 587),
        smtp_user=os.getenv("SMTP_USER", ""),
        smtp_pass=os.getenv("SMTP_PASS", ""),
        alert_email_to=os.getenv("ALERT_EMAIL_TO", ""),
    )
    if not SETTINGS_FILE.exists():
        save_settings(defaults)
        return defaults
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        merged = defaults.model_dump()
        for k, v in raw.items():
            # Keep env fallback if stored value is empty string for secrets
            if k in ("telegram_bot_token", "telegram_chat_id", "smtp_host", "smtp_user", "smtp_pass", "alert_email_to"):
                if v:
                    merged[k] = v
            else:
                merged[k] = v
        return AppSettings(**merged)
    except Exception:
        return defaults


def save_settings(settings: AppSettings) -> None:
    ensure_dirs()
    SETTINGS_FILE.write_text(settings.model_dump_json(indent=2), encoding="utf-8")


def load_history() -> list[dict[str, Any]]:
    ensure_dirs()
    if not HISTORY_FILE.exists():
        return []
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def append_history(entry: dict[str, Any]) -> None:
    history = load_history()
    history.insert(0, entry)
    history = history[:30]
    HISTORY_FILE.write_text(json.dumps(history, indent=2), encoding="utf-8")


def get_active_resume_path(settings: AppSettings | None = None) -> Path | None:
    s = settings or load_settings()
    if not s.active_resume_filename:
        return None
    p = RESUMES_DIR / s.active_resume_filename
    return p if p.exists() and p.is_file() else None
