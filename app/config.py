import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field

from .crypto import decrypt_bytes, encrypt_bytes

_default_data = str(Path(__file__).resolve().parent.parent / "data") if sys.platform == "win32" else "/data"
DATA_DIR = Path(os.getenv("DATA_DIR", _default_data))
USERS_FILE = DATA_DIR / "users.json"
USERS_DIR = DATA_DIR / "users"

# Legacy single-user paths (for automatic one-time migration)
LEGACY_SETTINGS_FILE = DATA_DIR / "settings.json"
LEGACY_HISTORY_FILE = DATA_DIR / "history.json"
LEGACY_STORAGE_STATE_FILE = DATA_DIR / "storage_state.json"
LEGACY_RESUMES_DIR = DATA_DIR / "resumes"
LEGACY_SCREENSHOT = DATA_DIR / "screenshots" / "latest.png"

APP_USERNAME = os.getenv("APP_USERNAME", "admin")
APP_PASSWORD = os.getenv("APP_PASSWORD", "changeme")
DISABLE_AUTH = os.getenv("DISABLE_AUTH", "true").lower() in ("1", "true", "yes")
SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_hex(32)
TIMEZONE = os.getenv("TZ", "Asia/Kolkata")
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://naukri.lan")

# v2 Dedicated Telegram Bot & Public One-Time Re-Auth
ADMIN_TELEGRAM_ID = os.getenv("ADMIN_TELEGRAM_ID", "").strip()
PUBLIC_REAUTH_ENABLED = os.getenv("PUBLIC_REAUTH_ENABLED", "true").lower() in ("1", "true", "yes")
PUBLIC_REAUTH_BASE_URL = os.getenv("PUBLIC_REAUTH_BASE_URL", "").strip().rstrip("/")
PUBLIC_REAUTH_HOST = os.getenv("PUBLIC_REAUTH_HOST", "").strip().lower()
PUBLIC_REAUTH_PORT = int(os.getenv("PUBLIC_REAUTH_PORT", "8096") or 8096)


class UserProfile(BaseModel):
    id: str
    name: str
    approved: bool = True
    is_admin: bool = False
    telegram_user_id: str = ""
    telegram_username: str = ""
    enabled: bool = False
    schedule_times: list[str] = Field(default_factory=lambda: ["09:05"])
    jitter_minutes: int = 15
    notify_on_success: bool = True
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
    last_run_at: str | None = None
    last_run_ok: bool | None = None
    last_run_message: str | None = None
    last_completed_slot: str | None = None  # "YYYY-MM-DD HH:MM"


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    USERS_DIR.mkdir(parents=True, exist_ok=True)


def user_dir(user_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", user_id) or "default"
    d = USERS_DIR / safe_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "resumes").mkdir(parents=True, exist_ok=True)
    (d / "screenshots").mkdir(parents=True, exist_ok=True)
    return d


def user_resumes_dir(user_id: str) -> Path:
    return user_dir(user_id) / "resumes"


def user_storage_file(user_id: str) -> Path:
    return user_dir(user_id) / "storage_state.json"


def user_screenshot_file(user_id: str) -> Path:
    return user_dir(user_id) / "screenshots" / "latest.png"


def user_history_file(user_id: str) -> Path:
    return user_dir(user_id) / "history.json"


# --- Encrypted-at-rest storage helpers ---

def write_storage_state(user_id: str, state: dict[str, Any]) -> None:
    sf = user_storage_file(user_id)
    sf.parent.mkdir(parents=True, exist_ok=True)
    enc = encrypt_bytes(json.dumps(state, indent=2).encode("utf-8"), DATA_DIR)
    sf.write_bytes(enc)


def read_storage_state(user_id: str) -> dict[str, Any] | None:
    sf = user_storage_file(user_id)
    if not sf.exists():
        return None
    try:
        raw = decrypt_bytes(sf.read_bytes(), DATA_DIR)
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def save_encrypted_resume(user_id: str, filename: str, content: bytes) -> None:
    rdir = user_resumes_dir(user_id)
    for old in rdir.iterdir():
        if old.is_file():
            old.unlink(missing_ok=True)
    dest = rdir / filename
    dest.write_bytes(encrypt_bytes(content, DATA_DIR))


def get_resume_meta(user: UserProfile) -> dict[str, Any] | None:
    if not user.active_resume_filename:
        return None
    p = user_resumes_dir(user.id) / user.active_resume_filename
    if not p.exists() or not p.is_file():
        return None
    stat = p.stat()
    return {
        "filename": p.name,
        "size_kb": round(stat.st_size / 1024, 1),
        "encrypted": True,
    }


def materialize_resume_temp(user: UserProfile) -> Path | None:
    if not user.active_resume_filename:
        return None
    p = user_resumes_dir(user.id) / user.active_resume_filename
    if not p.exists() or not p.is_file():
        return None
    raw = decrypt_bytes(p.read_bytes(), DATA_DIR)
    tmp_dir = Path(tempfile.mkdtemp(prefix="naukri_res_"))
    tmp_file = tmp_dir / p.name
    tmp_file.write_bytes(raw)
    return tmp_file


def save_encrypted_screenshot(user_id: str, png_bytes: bytes) -> None:
    shot = user_screenshot_file(user_id)
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(encrypt_bytes(png_bytes, DATA_DIR))


def read_screenshot_bytes(user_id: str) -> bytes | None:
    shot = user_screenshot_file(user_id)
    if not shot.exists():
        return None
    try:
        return decrypt_bytes(shot.read_bytes(), DATA_DIR)
    except Exception:
        return None


def clear_user_session(user_id: str) -> None:
    user_storage_file(user_id).unlink(missing_ok=True)
    user_screenshot_file(user_id).unlink(missing_ok=True)
    u = get_user(user_id)
    if u:
        u.last_auth_status = "unknown"
        u.last_auth_checked_at = None
        u.last_profile_name = None
        u.enabled = False
        upsert_user(u)


def _apply_env_fallbacks(u: UserProfile) -> UserProfile:
    tg_chat = u.telegram_chat_id or u.telegram_user_id or os.getenv("TELEGRAM_CHAT_ID", "")
    return u.model_copy(
        update={
            "telegram_bot_token": u.telegram_bot_token or os.getenv("TELEGRAM_BOT_TOKEN", ""),
            "telegram_chat_id": tg_chat,
            "smtp_host": u.smtp_host or os.getenv("SMTP_HOST", ""),
            "smtp_port": u.smtp_port or int(os.getenv("SMTP_PORT", "587") or 587),
            "smtp_user": u.smtp_user or os.getenv("SMTP_USER", ""),
            "smtp_pass": u.smtp_pass or os.getenv("SMTP_PASS", ""),
            "alert_email_to": u.alert_email_to or os.getenv("ALERT_EMAIL_TO", ""),
        }
    )


def _migrate_legacy_if_needed() -> list[UserProfile]:
    if not LEGACY_SETTINGS_FILE.exists() and not LEGACY_STORAGE_STATE_FILE.exists():
        return []

    raw: dict[str, Any] = {}
    if LEGACY_SETTINGS_FILE.exists():
        try:
            raw = json.loads(LEGACY_SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            raw = {}

    uid = "default"
    udir = user_dir(uid)

    if LEGACY_STORAGE_STATE_FILE.exists() and not user_storage_file(uid).exists():
        try:
            state = json.loads(LEGACY_STORAGE_STATE_FILE.read_text(encoding="utf-8"))
            write_storage_state(uid, state)
        except Exception:
            pass
    if LEGACY_RESUMES_DIR.exists():
        for f in LEGACY_RESUMES_DIR.iterdir():
            if f.is_file() and not (udir / "resumes" / f.name).exists():
                save_encrypted_resume(uid, f.name, f.read_bytes())
    if LEGACY_SCREENSHOT.exists() and not user_screenshot_file(uid).exists():
        save_encrypted_screenshot(uid, LEGACY_SCREENSHOT.read_bytes())
    if LEGACY_HISTORY_FILE.exists() and not user_history_file(uid).exists():
        shutil.copy2(LEGACY_HISTORY_FILE, user_history_file(uid))

    sched_time = raw.get("schedule_time", "09:05")
    profile = UserProfile(
        id=uid,
        name=raw.get("last_profile_name") or "Primary Profile",
        approved=True,
        is_admin=True,
        telegram_user_id=ADMIN_TELEGRAM_ID,
        enabled=bool(raw.get("enabled", False)),
        schedule_times=[sched_time] if sched_time else ["09:05"],
        jitter_minutes=int(raw.get("jitter_minutes", 15)),
        notify_on_success=bool(raw.get("notify_on_success", True)),
        active_resume_filename=raw.get("active_resume_filename"),
        telegram_bot_token=raw.get("telegram_bot_token", ""),
        telegram_chat_id=raw.get("telegram_chat_id", ""),
        smtp_host=raw.get("smtp_host", ""),
        smtp_port=int(raw.get("smtp_port", 587) or 587),
        smtp_user=raw.get("smtp_user", ""),
        smtp_pass=raw.get("smtp_pass", ""),
        alert_email_to=raw.get("alert_email_to", ""),
        last_auth_status=raw.get("last_auth_status", "unknown"),
        last_auth_checked_at=raw.get("last_auth_checked_at"),
        last_profile_name=raw.get("last_profile_name"),
    )
    save_users([profile])
    return [profile]


def load_users(*, with_env_fallback: bool = False) -> list[UserProfile]:
    ensure_dirs()
    if not USERS_FILE.exists():
        migrated = _migrate_legacy_if_needed()
        if migrated:
            return [_apply_env_fallbacks(u) for u in migrated] if with_env_fallback else migrated
        default_user = UserProfile(
            id="default",
            name="Primary Profile",
            approved=True,
            is_admin=True,
            telegram_user_id=ADMIN_TELEGRAM_ID,
        )
        save_users([default_user])
        return [_apply_env_fallbacks(default_user)] if with_env_fallback else [default_user]

    try:
        raw = json.loads(USERS_FILE.read_text(encoding="utf-8"))
        users = [UserProfile(**item) for item in raw.get("users", [])]
        # Auto-link admin Telegram ID to default user if not yet linked
        if ADMIN_TELEGRAM_ID and users:
            if not any(u.telegram_user_id == ADMIN_TELEGRAM_ID for u in users):
                users[0].telegram_user_id = ADMIN_TELEGRAM_ID
                users[0].is_admin = True
                users[0].approved = True
                save_users(users)
        return [_apply_env_fallbacks(u) for u in users] if with_env_fallback else users
    except Exception:
        return []


def save_users(users: list[UserProfile]) -> None:
    ensure_dirs()
    payload = {"users": [u.model_dump() for u in users]}
    USERS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def get_user(user_id: str, *, with_env_fallback: bool = False) -> UserProfile | None:
    for u in load_users(with_env_fallback=with_env_fallback):
        if u.id == user_id:
            return u
    return None


def get_user_by_telegram_id(tg_id: str, *, with_env_fallback: bool = False) -> UserProfile | None:
    tg_id = str(tg_id).strip()
    if not tg_id:
        return None
    for u in load_users(with_env_fallback=with_env_fallback):
        if str(u.telegram_user_id).strip() == tg_id:
            return u
    return None


def upsert_user(updated: UserProfile) -> UserProfile:
    users = load_users(with_env_fallback=False)
    for i, u in enumerate(users):
        if u.id == updated.id:
            users[i] = updated
            save_users(users)
            return updated
    users.append(updated)
    save_users(users)
    return updated


def delete_user(user_id: str) -> bool:
    users = load_users(with_env_fallback=False)
    new_users = [u for u in users if u.id != user_id]
    if len(new_users) == len(users):
        return False
    save_users(new_users)
    udir = USERS_DIR / re.sub(r"[^a-zA-Z0-9_-]", "", user_id)
    if udir.exists() and udir.is_dir():
        shutil.rmtree(udir, ignore_errors=True)
    return True


def load_history(user_id: str) -> list[dict[str, Any]]:
    hf = user_history_file(user_id)
    if not hf.exists():
        return []
    try:
        data = json.loads(hf.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def append_history(user_id: str, entry: dict[str, Any]) -> None:
    history = load_history(user_id)
    history.insert(0, entry)
    history = history[:30]
    user_history_file(user_id).write_text(json.dumps(history, indent=2), encoding="utf-8")
