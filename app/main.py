import asyncio
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import websockets
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel

from .config import (
    APP_PASSWORD,
    APP_USERNAME,
    DISABLE_AUTH,
    LATEST_SCREENSHOT,
    RESUMES_DIR,
    SECRET_KEY,
    TIMEZONE,
    AppSettings,
    append_history,
    ensure_dirs,
    get_active_resume_path,
    load_history,
    load_settings,
    save_settings,
)
from .naukri_bot import has_saved_session, import_cookies_json, import_curl_command, test_session, upload_resume
from .notifications import notify_alert, send_email, send_telegram
from .reauth_manager import NOVNC_PORT, reauth_manager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("naukri-updater")

SESSION_COOKIE = "naukri_updater_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
serializer = URLSafeTimedSerializer(SECRET_KEY)

TEMPLATES_DIR = Path(__file__).parent / "templates"
NOVNC_DIR = Path("/usr/share/novnc")

scheduler = AsyncIOScheduler(timezone=TIMEZONE)
run_lock = asyncio.Lock()
is_running = False


def _now_iso() -> str:
    return datetime.now(ZoneInfo(TIMEZONE)).isoformat(timespec="seconds")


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


async def execute_upload_job(trigger: str = "scheduled") -> dict[str, Any]:
    global is_running
    if run_lock.locked():
        return {"ok": False, "status": "busy", "message": "An upload job is already running."}

    async with run_lock:
        is_running = True
        try:
            settings = load_settings()
            resume_path = get_active_resume_path(settings)
            if not resume_path:
                res = {
                    "ok": False,
                    "status": "error",
                    "message": "No resume file uploaded yet. Please upload a PDF/DOCX resume in the UI.",
                }
            else:
                res = await upload_resume(resume_path)

            entry = {
                "timestamp": _now_iso(),
                "trigger": trigger,
                "ok": res["ok"],
                "status": res["status"],
                "resume": resume_path.name if resume_path else None,
                "message": res["message"],
            }
            append_history(entry)

            if not res["ok"]:
                is_auth = res["status"] == "auth_required"
                title = "Naukri Re-Authentication Required" if is_auth else "Naukri Resume Upload Failed"
                await notify_alert(
                    title,
                    f"Trigger: {trigger}\nDetails: {res['message']}",
                    is_auth_issue=is_auth,
                    screenshot_path=LATEST_SCREENSHOT if LATEST_SCREENSHOT.exists() else None,
                    settings=settings,
                )
            elif settings.notify_on_success:
                await notify_alert(
                    "Naukri Resume Updated",
                    f"File: {resume_path.name}\n{res['message']}",
                    is_success=True,
                    screenshot_path=LATEST_SCREENSHOT if LATEST_SCREENSHOT.exists() else None,
                    settings=settings,
                )
            return res
        finally:
            is_running = False


def sync_scheduler() -> None:
    settings = load_settings()
    job_id = "daily_naukri_upload"
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)

    if not settings.enabled:
        logger.info("Daily schedule is DISABLED.")
        return

    try:
        hh, mm = map(int, settings.schedule_time.split(":"))
    except Exception:
        hh, mm = 9, 5

    jitter_sec = max(0, int(settings.jitter_minutes)) * 60
    trigger = CronTrigger(hour=hh, minute=mm, jitter=jitter_sec, timezone=TIMEZONE)
    scheduler.add_job(
        execute_upload_job,
        trigger=trigger,
        id=job_id,
        kwargs={"trigger": "scheduled"},
        replace_existing=True,
    )
    logger.info("Scheduled daily Naukri upload at %02d:%02d (%s, jitter=%ds)", hh, mm, TIMEZONE, jitter_sec)


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_dirs()
    scheduler.start()
    sync_scheduler()
    yield
    await reauth_manager.stop()
    scheduler.shutdown(wait=False)


app = FastAPI(title="Naukri Daily Resume Updater", lifespan=lifespan)

if NOVNC_DIR.exists():
    app.mount("/novnc", StaticFiles(directory=str(NOVNC_DIR)), name="novnc")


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
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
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


@app.get("/api/status")
async def api_status(request: Request):
    _require_auth(request)
    s = load_settings()
    resume_path = get_active_resume_path(s)
    job = scheduler.get_job("daily_naukri_upload")
    next_run = job.next_run_time.isoformat(timespec="seconds") if job and job.next_run_time else None

    resume_info = None
    if resume_path:
        stat = resume_path.stat()
        resume_info = {
            "filename": resume_path.name,
            "size_kb": round(stat.st_size / 1024, 1),
            "uploaded_at": datetime.fromtimestamp(stat.st_mtime, ZoneInfo(TIMEZONE)).isoformat(timespec="seconds"),
        }

    return {
        "enabled": s.enabled,
        "schedule_time": s.schedule_time,
        "jitter_minutes": s.jitter_minutes,
        "notify_on_success": s.notify_on_success,
        "timezone": TIMEZONE,
        "next_run": next_run,
        "is_running": is_running,
        "reauth_active": reauth_manager.is_active,
        "reauth_mode": reauth_manager.mode,
        "has_saved_session": has_saved_session(),
        "last_auth_status": s.last_auth_status,
        "last_auth_checked_at": s.last_auth_checked_at,
        "last_profile_name": s.last_profile_name,
        "resume": resume_info,
        "has_screenshot": LATEST_SCREENSHOT.exists(),
        "disable_auth": DISABLE_AUTH,
        "history": load_history(),
    }


class ScheduleUpdate(BaseModel):
    enabled: bool
    schedule_time: str
    jitter_minutes: int = 15
    notify_on_success: bool = False


@app.post("/api/schedule")
async def api_update_schedule(payload: ScheduleUpdate, request: Request):
    _require_auth(request)
    try:
        hh, mm = map(int, payload.schedule_time.split(":"))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError
    except Exception:
        raise HTTPException(status_code=400, detail="schedule_time must be HH:MM (24-hour)")

    s = load_settings()
    s.enabled = payload.enabled
    s.schedule_time = f"{hh:02d}:{mm:02d}"
    s.jitter_minutes = max(0, min(120, payload.jitter_minutes))
    s.notify_on_success = payload.notify_on_success
    save_settings(s)
    sync_scheduler()
    return {"ok": True, "message": "Schedule updated."}


@app.post("/api/resume")
async def api_upload_resume(request: Request, file: UploadFile = File(...)):
    _require_auth(request)
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file selected.")
    ext = Path(file.filename).suffix.lower()
    if ext not in {".pdf", ".doc", ".docx"}:
        raise HTTPException(status_code=400, detail="Only .pdf, .doc, or .docx files are allowed.")

    safe_name = Path(file.filename).name.replace(" ", "_")
    dest = RESUMES_DIR / safe_name

    # Keep only the latest active resume file to save space
    for old in RESUMES_DIR.iterdir():
        if old.is_file() and old != dest:
            old.unlink(missing_ok=True)

    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Resume file exceeds 5 MB limit.")
    dest.write_bytes(content)

    s = load_settings()
    s.active_resume_filename = safe_name
    save_settings(s)
    return {"ok": True, "filename": safe_name, "size_kb": round(len(content) / 1024, 1)}


@app.post("/api/run-now")
async def api_run_now(request: Request):
    _require_auth(request)
    if run_lock.locked():
        return JSONResponse({"ok": False, "message": "A job is already running."}, status_code=409)
    res = await execute_upload_job(trigger="manual")
    return res


@app.post("/api/test-session")
async def api_test_session(request: Request):
    _require_auth(request)
    return await test_session()


@app.post("/api/reauth/start")
async def api_reauth_start(request: Request):
    _require_auth(request)
    ok, msg = await reauth_manager.start()
    return {"ok": ok, "message": msg, "active": reauth_manager.is_active, "mode": reauth_manager.mode}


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


@app.post("/api/import-cookies")
async def api_import_cookies(payload: CookieImport, request: Request):
    _require_auth(request)
    ok, msg = import_cookies_json(payload.cookies_json)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}


class CurlImport(BaseModel):
    curl_command: str


@app.post("/api/import-curl")
async def api_import_curl(payload: CurlImport, request: Request):
    _require_auth(request)
    ok, msg = import_curl_command(payload.curl_command)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}


@app.get("/api/settings")
async def api_get_settings(request: Request):
    _require_auth(request)
    s = load_settings()
    return {
        "telegram_bot_token_set": bool(s.telegram_bot_token),
        "telegram_chat_id": s.telegram_chat_id,
        "smtp_host": s.smtp_host,
        "smtp_port": s.smtp_port,
        "smtp_user": s.smtp_user,
        "smtp_pass_set": bool(s.smtp_pass),
        "alert_email_to": s.alert_email_to,
    }


class NotificationSettings(BaseModel):
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_pass: str = ""
    alert_email_to: str = ""


@app.post("/api/settings")
async def api_save_settings(payload: NotificationSettings, request: Request):
    _require_auth(request)
    s = load_settings()
    if payload.telegram_bot_token.strip():
        s.telegram_bot_token = payload.telegram_bot_token.strip()
    if payload.telegram_chat_id.strip():
        s.telegram_chat_id = payload.telegram_chat_id.strip()
    s.smtp_host = payload.smtp_host.strip()
    s.smtp_port = payload.smtp_port
    s.smtp_user = payload.smtp_user.strip()
    if payload.smtp_pass.strip():
        s.smtp_pass = payload.smtp_pass.strip()
    s.alert_email_to = payload.alert_email_to.strip()
    save_settings(s)
    return {"ok": True, "message": "Notification settings saved."}


@app.post("/api/test-telegram")
async def api_test_telegram(request: Request):
    _require_auth(request)
    ok, msg = await send_telegram("<b>Naukri Updater</b>\nTest notification from your homelab!")
    return {"ok": ok, "message": msg}


@app.post("/api/test-email")
async def api_test_email(request: Request):
    _require_auth(request)
    ok, msg = await send_email("[Naukri Updater] Test Alert", "Test email notification from your homelab!")
    return {"ok": ok, "message": msg}


@app.get("/api/screenshot/latest")
async def api_latest_screenshot(request: Request):
    _require_auth(request)
    if not LATEST_SCREENSHOT.exists():
        raise HTTPException(status_code=404, detail="No screenshot available yet.")
    return FileResponse(str(LATEST_SCREENSHOT), media_type="image/png")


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


@app.websocket("/websockify")
async def websockify_proxy(websocket: WebSocket):
    user = _verify_session_token(websocket.cookies.get(SESSION_COOKIE))
    if not user or not reauth_manager.is_active:
        await websocket.close(code=1008)
        return

    await websocket.accept(subprotocol="binary")
    target_uri = f"ws://127.0.0.1:{NOVNC_PORT}/websockify"
    try:
        async with websockets.connect(target_uri, subprotocols=["binary"]) as upstream:
            async def client_to_upstream():
                try:
                    while True:
                        msg = await websocket.receive()
                        if "bytes" in msg and msg["bytes"] is not None:
                            await upstream.send(msg["bytes"])
                        elif "text" in msg and msg["text"] is not None:
                            await upstream.send(msg["text"])
                except WebSocketDisconnect:
                    pass

            async def upstream_to_client():
                try:
                    async for msg in upstream:
                        if isinstance(msg, bytes):
                            await websocket.send_bytes(msg)
                        else:
                            await websocket.send_text(msg)
                except Exception:
                    pass

            await asyncio.gather(client_to_upstream(), upstream_to_client())
    except Exception as exc:
        logger.debug("noVNC websocket proxy closed: %s", exc)
        try:
            await websocket.close()
        except Exception:
            pass
