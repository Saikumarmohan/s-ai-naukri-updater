import asyncio
import hashlib
import logging
import re
import secrets
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, Field

from .config import (
    APP_PASSWORD,
    APP_USERNAME,
    DISABLE_AUTH,
    PUBLIC_REAUTH_BASE_URL,
    PUBLIC_REAUTH_ENABLED,
    PUBLIC_REAUTH_HOST,
    PUBLIC_REAUTH_PORT,
    SECRET_KEY,
    TIMEZONE,
    UserProfile,
    append_history,
    delete_user,
    ensure_dirs,
    get_resume_meta,
    get_user,
    load_history,
    load_users,
    materialize_resume_temp,
    read_screenshot_bytes,
    save_encrypted_resume,
    upsert_user,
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
from .telegram_bot import start_telegram_bot, stop_telegram_bot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("naukri-updater")

SESSION_COOKIE = "naukri_updater_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30
serializer = URLSafeTimedSerializer(SECRET_KEY)
TEMPLATES_DIR = Path(__file__).parent / "templates"

SERVER_STARTED_AT = datetime.now(ZoneInfo(TIMEZONE))
browser_lock = asyncio.Lock()
job_queue: asyncio.Queue[tuple[str, str, str | None]] = asyncio.Queue()
queued_keys: set[tuple[str, str]] = set()
running_user_id: str | None = None
_worker_task: asyncio.Task | None = None
_ticker_task: asyncio.Task | None = None

# One-time public re-auth tokens: token -> {"user_id": str, "expires_at": datetime}
_reauth_tokens: dict[str, dict[str, Any]] = {}


def _now() -> datetime:
    return datetime.now(ZoneInfo(TIMEZONE))


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


def _format_uptime() -> str:
    delta = _now() - SERVER_STARTED_AT
    total_sec = int(delta.total_seconds())
    days, rem = divmod(total_sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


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


def _validate_public_token(token: str | None) -> dict[str, Any] | None:
    if not token or not PUBLIC_REAUTH_ENABLED:
        return None
    info = _reauth_tokens.get(token)
    if not info:
        return None
    if _now() > info["expires_at"]:
        _reauth_tokens.pop(token, None)
        return None
    return info


def _deterministic_jitter_minutes(user_id: str, date_str: str, slot: str, max_jitter: int) -> int:
    if max_jitter <= 0:
        return 0
    digest = hashlib.sha256(f"{user_id}:{date_str}:{slot}".encode()).digest()
    return int.from_bytes(digest[:2], "big") % (max_jitter + 1)


def _compute_next_run(user: UserProfile, now: datetime) -> str | None:
    if not user.approved or not user.enabled or not user.schedule_times:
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
        tmp_resume: Path | None = None
        try:
            u = get_user(user_id)
            if not u:
                return {"ok": False, "status": "error", "message": "User not found."}

            tmp_resume = materialize_resume_temp(u)
            if not tmp_resume:
                res = {
                    "ok": False,
                    "status": "error",
                    "message": "No resume file uploaded yet. Please upload a PDF/DOCX resume.",
                }
            else:
                res = await upload_resume(user_id, tmp_resume)

            now_iso = _now_iso()
            append_history(
                user_id,
                {
                    "timestamp": now_iso,
                    "trigger": trigger,
                    "ok": res["ok"],
                    "status": res["status"],
                    "resume": u.active_resume_filename,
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
                    include_screenshot=True,
                )
            elif u.notify_on_success:
                await notify_alert(
                    user_id,
                    "Naukri Resume Updated",
                    f"File: {u.active_resume_filename}\n{res['message']}",
                    is_success=True,
                    include_screenshot=True,
                )
            return res
        finally:
            if tmp_resume and tmp_resume.parent.exists():
                shutil.rmtree(tmp_resume.parent, ignore_errors=True)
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
        if not u.approved or not u.enabled or not u.schedule_times:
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


async def _tg_run_now(user_id: str) -> dict[str, Any]:
    if browser_lock.locked():
        job_queue.put_nowait((user_id, "manual", None))
        return {"ok": True, "status": "busy", "message": "Queued"}
    return await execute_upload_job(user_id, trigger="manual")


async def _tg_get_next_run(user_id: str) -> str | None:
    u = get_user(user_id)
    return _compute_next_run(u, _now()) if u else None


async def _tg_get_server_status() -> dict[str, Any]:
    return {
        "uptime": _format_uptime(),
        "started_at": SERVER_STARTED_AT.isoformat(timespec="seconds"),
        "running": running_user_id is not None,
        "queued": job_queue.qsize(),
    }


class EphemeralReauthServer:
    """Runs the isolated public re-auth HTTP/WS server on :8096 ONLY while a 5-min token is active."""

    def __init__(self) -> None:
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None
        self._timer: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start_for(self, ttl_seconds: int = 300) -> None:
        async with self._lock:
            if not self.is_running:
                cfg = uvicorn.Config(
                    public_reauth_app,
                    host="0.0.0.0",
                    port=PUBLIC_REAUTH_PORT,
                    log_level="warning",
                )
                self._server = uvicorn.Server(cfg)
                self._server.install_signal_handlers = lambda: None
                self._task = asyncio.create_task(self._server.serve())
                # Wait briefly until socket is bound
                for _ in range(25):
                    if self._server.started or self._task.done():
                        break
                    await asyncio.sleep(0.1)
                logger.info("Ephemeral public re-auth server started on :%d", PUBLIC_REAUTH_PORT)

            if self._timer:
                self._timer.cancel()
            self._timer = asyncio.create_task(self._auto_shutdown(ttl_seconds))

    async def _auto_shutdown(self, ttl_seconds: int) -> None:
        try:
            await asyncio.sleep(ttl_seconds)
            logger.info("Ephemeral public re-auth server TTL expired; shutting down :%d", PUBLIC_REAUTH_PORT)
            await self.stop()
        except asyncio.CancelledError:
            pass

    async def stop(self) -> None:
        async with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            _reauth_tokens.clear()
            if self._server:
                self._server.should_exit = True
            if self._task:
                try:
                    await asyncio.wait_for(self._task, timeout=5)
                except Exception:
                    self._task.cancel()
            self._server = None
            self._task = None
            await reauth_manager.stop()
            logger.info("Ephemeral public re-auth server stopped on :%d", PUBLIC_REAUTH_PORT)


ephemeral_server = EphemeralReauthServer()


async def _tg_create_reauth_link(user_id: str) -> dict[str, Any]:
    if not PUBLIC_REAUTH_ENABLED or not PUBLIC_REAUTH_BASE_URL:
        return {"ok": False, "message": "Public re-auth link is not enabled."}
    if reauth_manager.is_active and reauth_manager.active_user_id != user_id:
        return {"ok": False, "message": "Another user is currently logging in. Please try again in 1 minute."}
    _reauth_tokens.clear()
    token = secrets.token_urlsafe(32)
    _reauth_tokens[token] = {
        "user_id": user_id,
        "expires_at": _now() + timedelta(minutes=5),
    }
    await ephemeral_server.start_for(300)
    return {"ok": True, "url": f"{PUBLIC_REAUTH_BASE_URL}/reauth/{token}"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _worker_task, _ticker_task
    ensure_dirs()
    load_users()
    _worker_task = asyncio.create_task(_queue_worker())
    _ticker_task = asyncio.create_task(_scheduler_ticker())
    await start_telegram_bot({
        "run_now": _tg_run_now,
        "get_next_run": _tg_get_next_run,
        "get_server_status": _tg_get_server_status,
        "create_reauth_link": _tg_create_reauth_link,
    })
    logger.info("Naukri multi-user v2 started (TZ=%s).", TIMEZONE)
    yield
    await stop_telegram_bot()
    await ephemeral_server.stop()
    for t in (_ticker_task, _worker_task):
        if t:
            t.cancel()


app = FastAPI(title="Naukri Daily Resume Updater", lifespan=lifespan)

# Dedicated isolated app for :8096 (NO admin routes, NO docs, ONLY public 1-time re-auth)
public_reauth_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def public_reauth_host_guard(request: Request, call_next):
    """Strictly isolate the public re-auth hostname so admin/user routes are never exposed."""
    if PUBLIC_REAUTH_HOST:
        req_host = (request.headers.get("host") or "").split(":")[0].strip().lower()
        if req_host == PUBLIC_REAUTH_HOST:
            path = request.url.path
            allowed = (
                path.startswith("/reauth/")
                or path.startswith("/api/reauth/public/")
                or path == "/health"
            )
            if not allowed:
                return JSONResponse({"detail": "Forbidden on public re-auth host"}, status_code=403)
    return await call_next(request)


@app.get("/health")
async def health():
    return {"status": "ok", "uptime": _format_uptime()}


@public_reauth_app.get("/reauth/{token}", response_class=HTMLResponse)
@app.get("/reauth/{token}", response_class=HTMLResponse)
async def public_reauth_page(token: str):
    info = _validate_public_token(token)
    if not info:
        return HTMLResponse("<h3>This login link is invalid or expired. Request a new one in Telegram.</h3>", status_code=403)
    ok, msg = await reauth_manager.start(info["user_id"])
    if not ok:
        return HTMLResponse(f"<h3>{msg}</h3>", status_code=503)
    html = (TEMPLATES_DIR / "reauth_public.html").read_text(encoding="utf-8").replace("{{TOKEN}}", token)
    return HTMLResponse(html)


@public_reauth_app.post("/api/reauth/public/{token}/save")
@app.post("/api/reauth/public/{token}/save")
async def public_reauth_save(token: str):
    info = _validate_public_token(token)
    if not info:
        raise HTTPException(status_code=403, detail="Invalid or expired token.")
    uid = info["user_id"]
    _reauth_tokens.pop(token, None)
    ok, msg = await reauth_manager.save_and_stop()
    u = get_user(uid, with_env_fallback=True)
    if u:
        await send_telegram(
            f"🔐 <b>Naukri Login</b>\n{'✅' if ok else '❌'} {msg}",
            user=u,
        )
    asyncio.create_task(_delayed_ephemeral_stop())
    return {"ok": ok, "message": msg}


@public_reauth_app.post("/api/reauth/public/{token}/cancel")
@app.post("/api/reauth/public/{token}/cancel")
async def public_reauth_cancel(token: str):
    info = _validate_public_token(token)
    if not info:
        raise HTTPException(status_code=403, detail="Invalid or expired token.")
    _reauth_tokens.pop(token, None)
    await reauth_manager.stop()
    asyncio.create_task(_delayed_ephemeral_stop())
    return {"ok": True}


async def _delayed_ephemeral_stop() -> None:
    await asyncio.sleep(1.0)
    await ephemeral_server.stop()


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
    return {
        "id": u.id,
        "name": u.name,
        "approved": u.approved,
        "is_admin": u.is_admin,
        "telegram_user_id": u.telegram_user_id,
        "telegram_username": u.telegram_username,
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
        "resume": get_resume_meta(u),
        "has_screenshot": read_screenshot_bytes(u.id) is not None,
    }


@app.get("/api/dashboard")
async def api_dashboard(request: Request):
    _require_auth(request)
    now = _now()
    users = load_users(with_env_fallback=False)
    return {
        "timezone": TIMEZONE,
        "uptime": _format_uptime(),
        "started_at": SERVER_STARTED_AT.isoformat(timespec="seconds"),
        "disable_auth": DISABLE_AUTH,
        "running_user_id": running_user_id,
        "queued_count": job_queue.qsize(),
        "reauth_active": reauth_manager.is_active,
        "reauth_user_id": reauth_manager.active_user_id,
        "reauth_mode": reauth_manager.mode,
        "users": [_serialize_user_summary(u, now) for u in users],
    }


class CreateUserPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)


@app.post("/api/users")
async def api_create_user(payload: CreateUserPayload, request: Request):
    _require_auth(request)
    slug = re.sub(r"[^a-z0-9]+", "-", payload.name.strip().lower()).strip("-") or "user"
    uid = f"{slug[:16]}-{secrets.token_hex(2)}"
    u = UserProfile(id=uid, name=payload.name.strip(), approved=True)
    upsert_user(u)
    return {"ok": True, "user": _serialize_user_summary(u, _now())}


@app.post("/api/users/{user_id}/approve")
async def api_approve_user(user_id: str, request: Request, approved: bool = True):
    _require_auth(request)
    u = get_user(user_id)
    if not u:
        raise HTTPException(status_code=404, detail="User not found.")
    u.approved = approved
    if not approved:
        u.enabled = False
    upsert_user(u)
    return {"ok": True, "approved": u.approved}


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
    notify_on_success: bool = True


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
    content = await file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Resume file exceeds 5 MB limit.")

    save_encrypted_resume(user_id, safe_name, content)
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
    clear_telegram_token: bool = False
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
    if payload.clear_telegram_token:
        u.telegram_bot_token = ""
    elif payload.telegram_bot_token.strip():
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
    png = read_screenshot_bytes(user_id)
    if not png:
        raise HTTPException(status_code=404, detail="No screenshot available yet.")
    return Response(content=png, media_type="image/png")


@public_reauth_app.websocket("/ws/live-screen")
@app.websocket("/ws/live-screen")
async def live_screen_ws(websocket: WebSocket):
    req_host = (websocket.headers.get("host") or "").split(":")[0].strip().lower()
    is_public_host = bool(PUBLIC_REAUTH_HOST and req_host == PUBLIC_REAUTH_HOST)

    token = websocket.query_params.get("token")
    pub_info = _validate_public_token(token)
    if is_public_host:
        if not pub_info or not reauth_manager.is_active or pub_info["user_id"] != reauth_manager.active_user_id:
            await websocket.close(code=1008)
            return
    else:
        admin_user = _verify_session_token(websocket.cookies.get(SESSION_COOKIE))
        if not (pub_info or admin_user) or not reauth_manager.is_active:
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
