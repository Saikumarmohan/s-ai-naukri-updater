import asyncio
import hashlib
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, Field

from .config import (
    APP_PASSWORD,
    APP_USERNAME,
    DISABLE_AUTH,
    SECRET_KEY,
    TIMEZONE,
    UserProfile,
    append_history,
    delete_user,
    ensure_dirs,
    get_active_resume_path,
    get_user,
    load_history,
    load_users,
    upsert_user,
    user_resumes_dir,
    user_screenshot_file,
)
from .naukri_bot import (
    has_saved_session,
    import_cookies_json,
    import_curl_command,
    test_session,
    upload_resume,
)
from .notifications import notify_alert, send_email, send_telegram
from .reauth_manager import reauth_manager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("naukri-updater")

SESSION_COOKIE = "naukri_updater_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30
serializer = URLSafeTimedSerializer(SECRET_KEY)
TEMPLATES_DIR = Path(__file__).parent / "templates"

browser_lock = asyncio.Lock()
job_queue: asyncio.Queue[tuple[str, str, str | None]] = asyncio.Queue()
queued_keys: set[tuple[str, str]] = set()
running_user_id: str | None = None
_worker_task: asyncio.Task | None = None
_ticker_task: asyncio.Task | None = None


def _now() -> datetime:
    return datetime.now(ZoneInfo(TIMEZONE))


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


def _verify_session_token(token: str | None) -> str | None:
    if DISABLE_AUTH:
        return "local"
    if not token:
        return None
    try:
        data = serializer.loads(token, max_age=SESSION_MAX_AGE)
        return data.get("user")
    except (BadSignature, SignatureExpired):
        return None


def _require_auth(request: Request) -> str:
    if DISABLE_AUTH:
        return "local"
    user = _verify_session_token(request.cookies.get(SESSION_COOKIE))
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def _deterministic_jitter_minutes(user_id: str, date_str: str, slot: str, max_jitter: int) -> int:
    if max_jitter <= 0:
        return 0
    digest = hashlib.sha256(f"{user_id}:{date_str}:{slot}".encode()).digest()
    return int.from_bytes(digest[:2], "big") % (max_jitter + 1)


def _compute_next_run(user: UserProfile, now: datetime) -> str | None:
    if not user.enabled or not user.schedule_times:
        return None
    candidates: list[datetime] = []
    for day_offset in (0, 1):
        d = (now + timedelta(days=day_offset)).date()
        d_str = d.isoformat()
        for slot in sorted(set(user.schedule_times)):
            try:
                hh, mm = map(int, slot.split(":"))
            except Exception:
                continue
            base_dt = datetime(d.year, d.month, d.day, hh, mm, tzinfo=ZoneInfo(TIMEZONE))
            jitter = _deterministic_jitter_minutes(user.id, d_str, slot, user.jitter_minutes)
            target = min(
                base_dt + timedelta(minutes=jitter),
                datetime(d.year, d.month, d.day, 23, 59, tzinfo=ZoneInfo(TIMEZONE)),
            )
            slot_key = f"{d_str} {slot}"
            if day_offset == 0 and user.last_completed_slot and user.last_completed_slot >= slot_key:
                continue
            if target > now or (day_offset == 0 and target <= now):
                candidates.append(target)
    if not candidates:
        return None
    return min(candidates).isoformat(timespec="minutes")


async def execute_upload_job(user_id: str, trigger: str = "scheduled", slot_key: str | None = None) -> dict[str, Any]:
    global running_user_id
    async with browser_lock:
        running_user_id = user_id
        try:
            u = get_user(user_id)
            if not u:
                return {"ok": False, "status": "error", "message": "User not found."}

            resume_path = get_active_resume_path(u)
            if not resume_path:
                res = {
                    "ok": False,
                    "status": "error",
                    "message": "No resume file uploaded yet. Please upload a PDF/DOCX resume.",
                }
            else:
                res = await upload_resume(user_id, resume_path)

            now_iso = _now_iso()
            shot = user_screenshot_file(user_id)
            append_history(
                user_id,
                {
                    "timestamp": now_iso,
                    "trigger": trigger,
                    "ok": res["ok"],
                    "status": res["status"],
                    "resume": resume_path.name if resume_path else None,
                    "message": res["message"],
                },
            )

            u = get_user(user_id) or u
            u.last_run_at = now_iso
            u.last_run_ok = res["ok"]
            u.last_run_message = res["message"]
            if slot_key and (not u.last_completed_slot or slot_key > u.last_completed_slot):
                u.last_completed_slot = slot_key
            upsert_user(u)

            if not res["ok"]:
                is_auth = res["status"] == "auth_required"
                title = "Naukri Re-Authentication Required" if is_auth else "Naukri Resume Upload Failed"
                await notify_alert(
                    user_id,
                    title,
                    f"Trigger: {trigger}\nDetails: {res['message']}",
                    is_auth_issue=is_auth,
                    screenshot_path=shot if shot.exists() else None,
                )
            elif u.notify_on_success:
                await notify_alert(
                    user_id,
                    "Naukri Resume Updated",
                    f"File: {resume_path.name}\n{res['message']}",
                    is_success=True,
                    screenshot_path=shot if shot.exists() else None,
                )
            return res
        finally:
            running_user_id = None


async def _queue_worker() -> None:
    while True:
        user_id, trigger, slot_key = await job_queue.get()
        try:
            logger.info("Running queued job: user=%s trigger=%s slot=%s", user_id, trigger, slot_key)
            await execute_upload_job(user_id, trigger=trigger, slot_key=slot_key)
        except Exception:
            logger.exception("Queue worker failed for user=%s", user_id)
        finally:
            if slot_key:
                queued_keys.discard((user_id, slot_key))
            job_queue.task_done()


def _check_schedules_and_catchup() -> None:
    now = _now()
    today_str = now.strftime("%Y-%m-%d")
    for u in load_users(with_env_fallback=False):
        if not u.enabled or not u.schedule_times:
            continue

        due_slots: list[tuple[str, datetime]] = []
        for slot in sorted(set(u.schedule_times)):
            try:
                hh, mm = map(int, slot.split(":"))
            except Exception:
                continue
            base_dt = datetime(now.year, now.month, now.day, hh, mm, tzinfo=ZoneInfo(TIMEZONE))
            jitter = _deterministic_jitter_minutes(u.id, today_str, slot, u.jitter_minutes)
            target_dt = min(
                base_dt + timedelta(minutes=jitter),
                datetime(now.year, now.month, now.day, 23, 59, tzinfo=ZoneInfo(TIMEZONE)),
            )
            slot_key = f"{today_str} {slot}"
            if now >= target_dt and (not u.last_completed_slot or u.last_completed_slot < slot_key):
                due_slots.append((slot_key, target_dt))

        if due_slots:
            # Run only the latest due slot for today (avoids duplicate catch-up bursts after downtime)
            latest_slot_key, target_dt = due_slots[-1]
            if (u.id, latest_slot_key) not in queued_keys:
                trigger = "catchup" if (now - target_dt) > timedelta(minutes=5) else "scheduled"
                queued_keys.add((u.id, latest_slot_key))
                job_queue.put_nowait((u.id, trigger, latest_slot_key))
                logger.info("Enqueued %s upload for user=%s slot=%s", trigger, u.id, latest_slot_key)


async def _scheduler_ticker() -> None:
    await asyncio.sleep(3)
    while True:
        try:
            _check_schedules_and_catchup()
        except Exception:
            logger.exception("Scheduler ticker error")
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _worker_task, _ticker_task
    ensure_dirs()
    load_users()  # Triggers legacy migration if needed
    _worker_task = asyncio.create_task(_queue_worker())
    _ticker_task = asyncio.create_task(_scheduler_ticker())
    logger.info("Naukri multi-user scheduler started (TZ=%s).", TIMEZONE)
    yield
    await reauth_manager.stop()
    for t in (_ticker_task, _worker_task):
        if t:
            t.cancel()


app = FastAPI(title="Naukri Daily Resume Updater", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if _verify_session_token(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse("/", status_code=302)
    return HTMLResponse((TEMPLATES_DIR / "login.html").read_text(encoding="utf-8"))


@app.post("/login")
async def login_submit(username: str = Form(...), password: str = Form(...)):
    ok_user = secrets.compare_digest(username.strip(), APP_USERNAME)
    ok_pass = secrets.compare_digest(password, APP_PASSWORD)
    if not (ok_user and ok_pass):
        html = (TEMPLATES_DIR / "login.html").read_text(encoding="utf-8")
        html = html.replace("<!--ERROR-->", '<div class="alert error">Invalid username or password.</div>')
        return HTMLResponse(html, status_code=401)

    token = serializer.dumps({"user": APP_USERNAME})
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie(SESSION_COOKIE, token, max_age=SESSION_MAX_AGE, httponly=True, samesite="lax")
    return resp


@app.post("/logout")
async def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if not _verify_session_token(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse("/login", status_code=302)
    return HTMLResponse((TEMPLATES_DIR / "index.html").read_text(encoding="utf-8"))


def _serialize_user_summary(u: UserProfile, now: datetime) -> dict[str, Any]:
    resume_path = get_active_resume_path(u)
    resume_info = None
    if resume_path:
        stat = resume_path.stat()
        resume_info = {
            "filename": resume_path.name,
            "size_kb": round(stat.st_size / 1024, 1),
            "uploaded_at": datetime.fromtimestamp(stat.st_mtime, ZoneInfo(TIMEZONE)).isoformat(timespec="seconds"),
        }
    return {
        "id": u.id,
        "name": u.name,
        "enabled": u.enabled,
        "schedule_times": u.schedule_times,
        "jitter_minutes": u.jitter_minutes,
        "notify_on_success": u.notify_on_success,
        "next_run": _compute_next_run(u, now),
        "has_saved_session": has_saved_session(u.id),
        "last_auth_status": u.last_auth_status,
        "last_auth_checked_at": u.last_auth_checked_at,
        "last_profile_name": u.last_profile_name,
        "last_run_at": u.last_run_at,
        "last_run_ok": u.last_run_ok,
        "last_run_message": u.last_run_message,
        "resume": resume_info,
        "has_screenshot": user_screenshot_file(u.id).exists(),
    }


@app.get("/api/dashboard")
async def api_dashboard(request: Request):
    _require_auth(request)
    now = _now()
    users = load_users(with_env_fallback=False)
    summaries = [_serialize_user_summary(u, now) for u in users]
    return {
        "timezone": TIMEZONE,
        "disable_auth": DISABLE_AUTH,
        "running_user_id": running_user_id,
        "queued_count": job_queue.qsize(),
        "reauth_active": reauth_manager.is_active,
        "reauth_user_id": reauth_manager.active_user_id,
        "reauth_mode": reauth_manager.mode,
        "users": summaries,
    }


class CreateUserPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


@app.post("/api/users")
async def api_create_user(payload: CreateUserPayload, request: Request):
    _require_auth(request)
    slug = re.sub(r"[^a-z0-9]+", "-", payload.name.strip().lower()).strip("-") or "user"
    uid = f"{slug[:16]}-{secrets.token_hex(2)}"
    u = UserProfile(id=uid, name=payload.name.strip())
    upsert_user(u)
    return {"ok": True, "user": _serialize_user_summary(u, _now())}


@app.delete("/api/users/{user_id}")
async def api_delete_user(user_id: str, request: Request):
    _require_auth(request)
    if running_user_id == user_id:
        raise HTTPException(status_code=409, detail="Cannot delete user while an upload job is running.")
    if reauth_manager.is_active and reauth_manager.active_user_id == user_id:
        await reauth_manager.stop()
    if not delete_user(user_id):
        raise HTTPException(status_code=404, detail="User not found.")
    return {"ok": True}


@app.get("/api/users/{user_id}")
async def api_get_user(user_id: str, request: Request):
    _require_auth(request)
    u = get_user(user_id, with_env_fallback=False)
    if not u:
        raise HTTPException(status_code=404, detail="User not found.")
    u_eff = get_user(user_id, with_env_fallback=True) or u
    summary = _serialize_user_summary(u, _now())
    summary["history"] = load_history(user_id)
    summary["settings"] = {
        "telegram_bot_token_set": bool(u.telegram_bot_token),
        "telegram_bot_token_global": bool(u_eff.telegram_bot_token and not u.telegram_bot_token),
        "telegram_chat_id": u.telegram_chat_id,
        "telegram_chat_id_global": u_eff.telegram_chat_id if not u.telegram_chat_id else "",
        "smtp_host": u.smtp_host,
        "smtp_port": u.smtp_port,
        "smtp_user": u.smtp_user,
        "smtp_pass_set": bool(u.smtp_pass),
        "alert_email_to": u.alert_email_to,
    }
    return summary


class ScheduleUpdate(BaseModel):
    name: str | None = None
    enabled: bool
    schedule_times: list[str]
    jitter_minutes: int = 15
    notify_on_success: bool = False


@app.post("/api/users/{user_id}/schedule")
async def api_update_schedule(user_id: str, payload: ScheduleUpdate, request: Request):
    _require_auth(request)
    u = get_user(user_id)
    if not u:
        raise HTTPException(status_code=404, detail="User not found.")

    if not payload.schedule_times or len(payload.schedule_times) > 3:
        raise HTTPException(status_code=400, detail="Provide between 1 and 3 daily schedule times.")

    normalized_times: list[str] = []
    for t in payload.schedule_times:
        try:
            hh, mm = map(int, t.strip().split(":"))
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError
            formatted = f"{hh:02d}:{mm:02d}"
            if formatted not in normalized_times:
                normalized_times.append(formatted)
        except Exception:
            raise HTTPException(status_code=400, detail=f"Invalid time '{t}'. Use HH:MM (24-hour).")

    if payload.name and payload.name.strip():
        u.name = payload.name.strip()[:60]
    u.enabled = payload.enabled
    u.schedule_times = sorted(normalized_times)
    u.jitter_minutes = max(0, min(120, payload.jitter_minutes))
    u.notify_on_success = payload.notify_on_success
    upsert_user(u)
    return {"ok": True, "message": "Schedule updated."}


@app.post("/api/users/{user_id}/resume")
async def api_upload_resume(user_id: str, request: Request, file: UploadFile = File(...)):
    _require_auth(request)
    u = get_user(user_id)
    if not u:
        raise HTTPException(status_code=404, detail="User not found.")
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file selected.")
    ext = Path(file.filename).suffix.lower()
    if ext not in {".pdf", ".doc", ".docx"}:
        raise HTTPException(status_code=400, detail="Only .pdf, .doc, or .docx files are allowed.")

    safe_name = Path(file.filename).name.replace(" ", "_")
    rdir = user_resumes_dir(user_id)
    dest = rdir / safe_name

    for old in rdir.iterdir():
        if old.is_file() and old != dest:
            old.unlink(missing_ok=True)

    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Resume file exceeds 5 MB limit.")
    dest.write_bytes(content)

    u.active_resume_filename = safe_name
    upsert_user(u)
    return {"ok": True, "filename": safe_name, "size_kb": round(len(content) / 1024, 1)}


@app.post("/api/users/{user_id}/run-now")
async def api_run_now(user_id: str, request: Request):
    _require_auth(request)
    if not get_user(user_id):
        raise HTTPException(status_code=404, detail="User not found.")
    if browser_lock.locked():
        return JSONResponse({"ok": False, "message": "Another browser job is currently running. Try again in a few seconds."}, status_code=409)
    return await execute_upload_job(user_id, trigger="manual")


@app.post("/api/users/{user_id}/test-session")
async def api_test_session(user_id: str, request: Request):
    _require_auth(request)
    if not get_user(user_id):
        raise HTTPException(status_code=404, detail="User not found.")
    if browser_lock.locked():
        return JSONResponse({"ok": False, "message": "Another browser job is currently running."}, status_code=409)
    async with browser_lock:
        return await test_session(user_id)


@app.post("/api/users/{user_id}/reauth/start")
async def api_reauth_start(user_id: str, request: Request):
    _require_auth(request)
    if not get_user(user_id):
        raise HTTPException(status_code=404, detail="User not found.")
    ok, msg = await reauth_manager.start(user_id)
    return {"ok": ok, "message": msg, "active": reauth_manager.is_active, "mode": reauth_manager.mode, "user_id": user_id}


@app.post("/api/reauth/save")
async def api_reauth_save(request: Request):
    _require_auth(request)
    ok, msg = await reauth_manager.save_and_stop()
    return {"ok": ok, "message": msg, "active": reauth_manager.is_active}


@app.post("/api/reauth/stop")
async def api_reauth_stop(request: Request):
    _require_auth(request)
    await reauth_manager.stop()
    return {"ok": True, "message": "Re-auth browser closed.", "active": False}


class CookieImport(BaseModel):
    cookies_json: str


@app.post("/api/users/{user_id}/import-cookies")
async def api_import_cookies(user_id: str, payload: CookieImport, request: Request):
    _require_auth(request)
    if not get_user(user_id):
        raise HTTPException(status_code=404, detail="User not found.")
    ok, msg = import_cookies_json(user_id, payload.cookies_json)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}


class CurlImport(BaseModel):
    curl_command: str


@app.post("/api/users/{user_id}/import-curl")
async def api_import_curl(user_id: str, payload: CurlImport, request: Request):
    _require_auth(request)
    if not get_user(user_id):
        raise HTTPException(status_code=404, detail="User not found.")
    ok, msg = import_curl_command(user_id, payload.curl_command)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}


class NotificationSettings(BaseModel):
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_pass: str = ""
    alert_email_to: str = ""


@app.post("/api/users/{user_id}/settings")
async def api_save_settings(user_id: str, payload: NotificationSettings, request: Request):
    _require_auth(request)
    u = get_user(user_id)
    if not u:
        raise HTTPException(status_code=404, detail="User not found.")
    if payload.telegram_bot_token.strip():
        u.telegram_bot_token = payload.telegram_bot_token.strip()
    u.telegram_chat_id = payload.telegram_chat_id.strip()
    u.smtp_host = payload.smtp_host.strip()
    u.smtp_port = payload.smtp_port
    u.smtp_user = payload.smtp_user.strip()
    if payload.smtp_pass.strip():
        u.smtp_pass = payload.smtp_pass.strip()
    u.alert_email_to = payload.alert_email_to.strip()
    upsert_user(u)
    return {"ok": True, "message": "Notification settings saved."}


@app.post("/api/users/{user_id}/test-telegram")
async def api_test_telegram(user_id: str, request: Request):
    _require_auth(request)
    u = get_user(user_id, with_env_fallback=True)
    if not u:
        raise HTTPException(status_code=404, detail="User not found.")
    ok, msg = await send_telegram(f"<b>[{u.name}] Naukri Updater</b>\nTest notification from your homelab!", user=u)
    return {"ok": ok, "message": msg}


@app.post("/api/users/{user_id}/test-email")
async def api_test_email(user_id: str, request: Request):
    _require_auth(request)
    u = get_user(user_id, with_env_fallback=True)
    if not u:
        raise HTTPException(status_code=404, detail="User not found.")
    ok, msg = await send_email(f"[Naukri Updater] [{u.name}] Test Alert", "Test email notification from your homelab!", user=u)
    return {"ok": ok, "message": msg}


@app.get("/api/users/{user_id}/screenshot/latest")
async def api_latest_screenshot(user_id: str, request: Request):
    _require_auth(request)
    shot = user_screenshot_file(user_id)
    if not shot.exists():
        raise HTTPException(status_code=404, detail="No screenshot available yet.")
    return FileResponse(str(shot), media_type="image/png")


@app.websocket("/ws/live-screen")
async def live_screen_ws(websocket: WebSocket):
    user = _verify_session_token(websocket.cookies.get(SESSION_COOKIE))
    if not user or not reauth_manager.is_active:
        await websocket.close(code=1008)
        return

    await websocket.accept()

    async def send_frames():
        try:
            while reauth_manager.is_active:
                frame = await reauth_manager.screenshot_jpeg()
                if frame:
                    await websocket.send_bytes(frame)
                await asyncio.sleep(0.25)
        except Exception:
            pass

    async def recv_inputs():
        try:
            while True:
                data = await websocket.receive_json()
                await reauth_manager.handle_input(data)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass

    await asyncio.gather(send_frames(), recv_inputs())
