import logging
import os
from pathlib import Path
from typing import Any, Callable, Coroutine

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .config import (
    ADMIN_TELEGRAM_ID,
    PUBLIC_REAUTH_BASE_URL,
    PUBLIC_REAUTH_ENABLED,
    TIMEZONE,
    UserProfile,
    clear_user_session,
    delete_user,
    get_resume_meta,
    get_user,
    get_user_by_telegram_id,
    load_users,
    save_encrypted_resume,
    upsert_user,
)
from .naukri_bot import import_cookies_json, import_curl_command, test_session

logger = logging.getLogger("naukri-updater.tgbot")

BTN_STATUS = "📊 My Status"
BTN_RUN = "▶️ Run Now"
BTN_UPLOAD = "📄 Upload Resume"
BTN_SCHEDULE = "⏰ Schedule"
BTN_LOGIN = "🔐 Login / Refresh"
BTN_SERVER = "🖥 Server Status"
BTN_ADMIN = "👑 Admin"

_awaiting_input: dict[str, str] = {}  # tg_id -> "curl" | "times"
_app: Application | None = None
_hooks: dict[str, Callable[..., Coroutine[Any, Any, Any]]] = {}


def _main_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(BTN_STATUS), KeyboardButton(BTN_RUN)],
        [KeyboardButton(BTN_UPLOAD), KeyboardButton(BTN_SCHEDULE)],
        [KeyboardButton(BTN_LOGIN), KeyboardButton(BTN_SERVER)],
    ]
    if is_admin:
        rows.append([KeyboardButton(BTN_ADMIN)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def _is_admin_tg(tg_id: str) -> bool:
    return bool(ADMIN_TELEGRAM_ID and str(tg_id) == str(ADMIN_TELEGRAM_ID))


async def _ensure_approved(update: Update) -> UserProfile | None:
    tg_user = update.effective_user
    if not tg_user:
        return None
    tg_id = str(tg_user.id)
    u = get_user_by_telegram_id(tg_id)
    if u and u.approved:
        return u
    if _is_admin_tg(tg_id):
        if u:
            u.approved = True
            u.is_admin = True
            return upsert_user(u)
    if update.message:
        await update.message.reply_text(
            "⏳ Your access is pending admin approval.\n"
            f"Your Telegram ID: <code>{tg_id}</code>",
            parse_mode="HTML",
        )
    elif update.callback_query:
        await update.callback_query.answer("Access pending admin approval.", show_alert=True)
    return None


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg_user = update.effective_user
    if not tg_user or not update.message:
        return
    tg_id = str(tg_user.id)
    u = get_user_by_telegram_id(tg_id)
    is_adm = _is_admin_tg(tg_id)

    if u:
        if is_adm and not u.approved:
            u.approved = True
            u.is_admin = True
            upsert_user(u)
        if u.approved:
            await update.message.reply_text(
                f"👋 Welcome back, <b>{u.name}</b>!\nUse the menu below to manage your Naukri resume updates.",
                parse_mode="HTML",
                reply_markup=_main_keyboard(is_admin=is_adm or u.is_admin),
            )
            return
        await update.message.reply_text(
            f"⏳ Your request is still pending admin approval.\nTelegram ID: <code>{tg_id}</code>",
            parse_mode="HTML",
        )
        return

    full_name = tg_user.full_name or tg_user.username or f"User {tg_id}"
    new_u = UserProfile(
        id=f"tg-{tg_id}",
        name=full_name[:60],
        approved=is_adm,
        is_admin=is_adm,
        telegram_user_id=tg_id,
        telegram_username=tg_user.username or "",
        notify_on_success=True,
    )
    upsert_user(new_u)

    if is_adm:
        await update.message.reply_text(
            f"👑 Admin profile ready for <b>{new_u.name}</b>!",
            parse_mode="HTML",
            reply_markup=_main_keyboard(is_admin=True),
        )
        return

    await update.message.reply_text(
        "⏳ <b>Access Requested</b>\n"
        f"Your Telegram ID (<code>{tg_id}</code>) has been sent to the admin for approval.",
        parse_mode="HTML",
    )

    if ADMIN_TELEGRAM_ID:
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Approve", callback_data=f"adm:approve:{new_u.id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"adm:reject:{new_u.id}"),
            ]
        ])
        uname = f" (@{tg_user.username})" if tg_user.username else ""
        try:
            await context.bot.send_message(
                chat_id=ADMIN_TELEGRAM_ID,
                text=f"🆕 <b>New User Request</b>\nName: {full_name}{uname}\nTelegram ID: <code>{tg_id}</code>",
                parse_mode="HTML",
                reply_markup=kb,
            )
        except Exception as exc:
            logger.warning("Failed to notify admin of new user: %s", exc)


async def show_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = await _ensure_approved(update)
    if not u or not update.message:
        return
    meta = get_resume_meta(u)
    resume_txt = f"{meta['filename']} ({meta['size_kb']} KB, 🔒 encrypted)" if meta else "Not uploaded"
    auth_icon = "✅" if u.last_auth_status == "valid" else ("❌" if u.last_auth_status == "expired" else "⚠️")
    sched_txt = "🟢 ON" if u.enabled else "⏸ OFF"
    slots_txt = ", ".join(u.schedule_times) if u.schedule_times else "None"
    next_run = await _hooks["get_next_run"](u.id) if "get_next_run" in _hooks else None
    last_txt = f"{'✅' if u.last_run_ok else '❌'} {u.last_run_message}" if u.last_run_message else "No runs yet"

    await update.message.reply_text(
        f"📊 <b>My Naukri Status</b>\n\n"
        f"👤 <b>Profile:</b> {u.name}\n"
        f"🔐 <b>Session:</b> {auth_icon} {u.last_auth_status}\n"
        f"📄 <b>Resume:</b> {resume_txt}\n"
        f"⏰ <b>Auto-Upload:</b> {sched_txt} ({slots_txt} {TIMEZONE})\n"
        f"🎲 <b>Random Jitter:</b> +{u.jitter_minutes}m window (natural timing)\n"
        f"⏭ <b>Next Run:</b> {next_run or 'Paused'}\n"
        f"🔔 <b>Success Alerts:</b> {'ON' if u.notify_on_success else 'OFF'}\n"
        f"📌 <b>Last Run:</b> {last_txt}",
        parse_mode="HTML",
        reply_markup=_main_keyboard(is_admin=_is_admin_tg(u.telegram_user_id) or u.is_admin),
    )


async def show_server_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = await _ensure_approved(update)
    if not u or not update.message:
        return
    st = await _hooks["get_server_status"]()
    await update.message.reply_text(
        f"🖥 <b>Server Status</b>\n\n"
        f"🟢 <b>State:</b> Online\n"
        f"⏱ <b>Uptime:</b> {st['uptime']}\n"
        f"🕒 <b>Started At:</b> {st['started_at']}\n"
        f"⚙️ <b>Browser Job:</b> {'Running' if st['running'] else 'Idle'} (Queue: {st['queued']})\n"
        f"🔄 <b>Power-Cut Recovery:</b> Enabled (missed runs auto-catch up when back online)",
        parse_mode="HTML",
    )


async def run_now_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = await _ensure_approved(update)
    if not u or not update.message:
        return
    await update.message.reply_text("⏳ Queued your resume upload! You'll receive a confirmation + screenshot once finished.")
    res = await _hooks["run_now"](u.id)
    if res.get("status") == "busy":
        await update.message.reply_text("⏳ Another upload is running right now — yours has been queued and will run next.")


async def prompt_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = await _ensure_approved(update)
    if not u or not update.message:
        return
    await update.message.reply_text(
        "📄 <b>Upload Resume</b>\n"
        "Send your <code>.pdf</code>, <code>.doc</code>, or <code>.docx</code> file directly in this chat (max 5 MB). "
        "It will be encrypted at rest.",
        parse_mode="HTML",
    )


def _schedule_text(u: UserProfile) -> str:
    return (
        f"⏰ <b>Schedule Settings</b>\n"
        f"Status: <b>{'ON' if u.enabled else 'OFF'}</b>\n"
        f"Daily Times (max 3): <b>{', '.join(u.schedule_times)}</b> ({TIMEZONE})\n"
        f"🎲 Random Jitter: <b>0–{u.jitter_minutes} min</b> (shifts exact run time slightly each day)"
    )


def _schedule_keyboard(u: UserProfile) -> InlineKeyboardMarkup:
    presets = ["08:30", "13:30", "18:30"]
    preset_btns = []
    for p in presets:
        active = "✅ " if p in u.schedule_times else ""
        preset_btns.append(InlineKeyboardButton(f"{active}{p}", callback_data=f"sch:slot:{p}"))

    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{'⏸ Turn OFF' if u.enabled else '▶️ Turn ON'}", callback_data="sch:toggle")],
        preset_btns,
        [
            InlineKeyboardButton(
                f"🔔 Alerts: {'ON' if u.notify_on_success else 'OFF'}",
                callback_data="sch:notify",
            ),
            InlineKeyboardButton(
                f"🎲 Jitter: {u.jitter_minutes}m",
                callback_data="sch:jitter",
            ),
        ],
        [InlineKeyboardButton("✏️ Set Custom Times (up to 3)", callback_data="sch:custom")],
    ])


async def show_schedule_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = await _ensure_approved(update)
    if not u or not update.message:
        return
    await update.message.reply_text(
        _schedule_text(u),
        parse_mode="HTML",
        reply_markup=_schedule_keyboard(u),
    )


async def show_login_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = await _ensure_approved(update)
    if not u or not update.message:
        return
    buttons = []
    if PUBLIC_REAUTH_ENABLED and PUBLIC_REAUTH_BASE_URL:
        buttons.append([InlineKeyboardButton("🌐 Open 1-Tap Live Login (5 min link)", callback_data="auth:link")])
    buttons.append([InlineKeyboardButton("📋 Paste cURL / Cookies JSON", callback_data="auth:curl")])
    buttons.append([InlineKeyboardButton("✅ Verify Current Session", callback_data="auth:verify")])
    buttons.append([
        InlineKeyboardButton("🔓 Logout Naukri", callback_data="auth:logout"),
        InlineKeyboardButton("🗑 Delete My Profile", callback_data="auth:delete_confirm"),
    ])
    await update.message.reply_text(
        "🔐 <b>Naukri Login &amp; Account</b>\nManage your Naukri session or remove your data anytime:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def show_admin_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg_user = update.effective_user
    if not tg_user or not update.message or not _is_admin_tg(str(tg_user.id)):
        return
    users = load_users()
    lines = ["👑 <b>Admin — Users Overview</b>\n"]
    kb_rows = []
    for usr in users:
        app_ico = "✅" if usr.approved else "⏳"
        auth_ico = "🔐OK" if usr.last_auth_status == "valid" else "⚠️Auth"
        run_ico = "✅" if usr.last_run_ok else ("❌" if usr.last_run_ok is False else "—")
        lines.append(f"{app_ico} <b>{usr.name}</b> | {'ON' if usr.enabled else 'OFF'} | {auth_ico} | Last: {run_ico}")
        if not usr.approved:
            kb_rows.append([
                InlineKeyboardButton(f"✅ Approve {usr.name}", callback_data=f"adm:approve:{usr.id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"adm:reject:{usr.id}"),
            ])
        elif not usr.is_admin:
            kb_rows.append([InlineKeyboardButton(f"🚫 Revoke {usr.name}", callback_data=f"adm:revoke:{usr.id}")])
    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(kb_rows) if kb_rows else None,
    )


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = await _ensure_approved(update)
    if not u or not update.message or not update.message.document:
        return
    doc = update.message.document
    fname = (doc.file_name or "resume.pdf").replace(" ", "_")
    ext = Path(fname).suffix.lower()
    if ext not in {".pdf", ".doc", ".docx"}:
        await update.message.reply_text("❌ Only `.pdf`, `.doc`, or `.docx` files are supported.")
        return
    if (doc.file_size or 0) > 5 * 1024 * 1024:
        await update.message.reply_text("❌ File exceeds the 5 MB limit.")
        return

    tg_file = await doc.get_file()
    raw = bytes(await tg_file.download_as_bytearray())
    save_encrypted_resume(u.id, fname, raw)
    u.active_resume_filename = fname
    upsert_user(u)
    await update.message.reply_text(
        f"✅ Saved <b>{fname}</b> ({round(len(raw)/1024, 1)} KB, 🔒 encrypted at rest).\n"
        "Tap <b>▶️ Run Now</b> to test uploading it immediately!",
        parse_mode="HTML",
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not update.effective_user:
        return
    data = q.data
    tg_id = str(update.effective_user.id)

    if data.startswith("adm:"):
        if not _is_admin_tg(tg_id):
            await q.answer("Admin only.", show_alert=True)
            return
        _, action, target_uid = data.split(":", 2)
        target = get_user(target_uid)
        if not target:
            await q.answer("User not found.")
            return
        if action == "approve":
            target.approved = True
            upsert_user(target)
            await q.answer("Approved!")
            await q.edit_message_text(f"✅ Approved <b>{target.name}</b>.", parse_mode="HTML")
            if target.telegram_user_id:
                try:
                    await context.bot.send_message(
                        chat_id=target.telegram_user_id,
                        text="🎉 <b>You're approved!</b> Tap /start to open the menu.",
                        parse_mode="HTML",
                        reply_markup=_main_keyboard(is_admin=False),
                    )
                except Exception:
                    pass
        elif action == "revoke":
            target.approved = False
            target.enabled = False
            upsert_user(target)
            await q.answer("Revoked.")
            await q.edit_message_text(f"🚫 Revoked access for <b>{target.name}</b>.", parse_mode="HTML")
        elif action == "reject":
            name = target.name
            delete_user(target_uid)
            await q.answer("Rejected & removed.")
            await q.edit_message_text(f"❌ Rejected <b>{name}</b>.", parse_mode="HTML")
        return

    u = await _ensure_approved(update)
    if not u:
        return

    if data == "sch:toggle":
        u.enabled = not u.enabled
        upsert_user(u)
        await q.answer("Updated!")
        await q.edit_message_text(_schedule_text(u), parse_mode="HTML", reply_markup=_schedule_keyboard(u))
    elif data.startswith("sch:slot:"):
        slot = data.split(":", 2)[2]
        if slot in u.schedule_times:
            if len(u.schedule_times) == 1:
                await q.answer("Keep at least 1 time slot.", show_alert=True)
                return
            u.schedule_times.remove(slot)
        else:
            if len(u.schedule_times) >= 3:
                await q.answer("Max 3 times per day.", show_alert=True)
                return
            u.schedule_times.append(slot)
            u.schedule_times = sorted(u.schedule_times)
        upsert_user(u)
        await q.answer("Updated!")
        await q.edit_message_text(_schedule_text(u), parse_mode="HTML", reply_markup=_schedule_keyboard(u))
    elif data == "sch:jitter":
        cycle = [0, 5, 15, 30]
        try:
            idx = cycle.index(u.jitter_minutes)
            u.jitter_minutes = cycle[(idx + 1) % len(cycle)]
        except ValueError:
            u.jitter_minutes = 15
        upsert_user(u)
        await q.answer(f"Jitter set to 0–{u.jitter_minutes}m")
        await q.edit_message_text(_schedule_text(u), parse_mode="HTML", reply_markup=_schedule_keyboard(u))
    elif data == "sch:notify":
        u.notify_on_success = not u.notify_on_success
        upsert_user(u)
        await q.answer(f"Success alerts {'ON' if u.notify_on_success else 'OFF'}")
        await q.edit_message_reply_markup(reply_markup=_schedule_keyboard(u))
    elif data == "sch:custom":
        _awaiting_input[tg_id] = "times"
        await q.answer()
        await q.message.reply_text(
            "✏️ Send 1 to 3 times in 24-hour `HH:MM` format separated by spaces.\nExample: `08:30 13:45 18:15`",
            parse_mode="Markdown",
        )
    elif data == "auth:link":
        await q.answer("Generating private link...")
        res = await _hooks["create_reauth_link"](u.id)
        if not res["ok"]:
            await q.message.reply_text(f"⚠️ {res['message']}")
        else:
            await q.message.reply_text(
                f"🔐 <b>Private 1-Time Login Link</b> (expires in 5 mins):\n{res['url']}\n\n"
                "Open it, log into Naukri, and tap <b>Save Session &amp; Close</b>.\n"
                "<i>🔒 Temporary login server started — it shuts down automatically after 5 minutes or right after you save.</i>",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
    elif data == "auth:curl":
        _awaiting_input[tg_id] = "curl"
        await q.answer()
        await q.message.reply_text(
            "📋 Paste your browser <b>Copy as cURL (bash)</b> or <b>Cookie-Editor JSON</b> for naukri.com.\n"
            "<i>Your message will be deleted immediately after import for privacy.</i>",
            parse_mode="HTML",
        )
    elif data == "auth:verify":
        await q.answer("Checking session...")
        res = await test_session(u.id)
        ico = "✅" if res["ok"] else "❌"
        await q.message.reply_text(f"{ico} {res['message']}")
    elif data == "auth:logout":
        clear_user_session(u.id)
        await q.answer("Logged out of Naukri.")
        await q.message.reply_text(
            "🔓 Logged out of Naukri, deleted your saved session cookies, and paused auto-uploads."
        )
    elif data == "auth:delete_confirm":
        await q.answer()
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("⚠️ Yes, Delete Everything", callback_data="auth:delete_yes"),
                InlineKeyboardButton("Cancel", callback_data="auth:delete_cancel"),
            ]
        ])
        await q.message.reply_text(
            "⚠️ <b>Delete Profile?</b>\nThis will permanently delete your resume, Naukri cookies, history, and screenshots.",
            parse_mode="HTML",
            reply_markup=kb,
        )
    elif data == "auth:delete_cancel":
        await q.answer("Cancelled.")
        await q.edit_message_text("Cancelled — your profile was not deleted.")
    elif data == "auth:delete_yes":
        if u.is_admin:
            await q.answer("Admin profile cannot self-delete from Telegram.", show_alert=True)
            return
        delete_user(u.id)
        await q.answer("Profile deleted.")
        await q.edit_message_text("🗑 Deleting your data...")
        await q.message.reply_text(
            "🗑 Your profile, resume, cookies, and history have been permanently deleted.",
            reply_markup=ReplyKeyboardRemove(),
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text or not update.effective_user:
        return
    txt = update.message.text.strip()
    tg_id = str(update.effective_user.id)

    if txt == BTN_STATUS:
        return await show_status(update, context)
    if txt == BTN_RUN:
        return await run_now_cmd(update, context)
    if txt == BTN_UPLOAD:
        return await prompt_upload(update, context)
    if txt == BTN_SCHEDULE:
        return await show_schedule_menu(update, context)
    if txt == BTN_LOGIN:
        return await show_login_menu(update, context)
    if txt == BTN_SERVER:
        return await show_server_status(update, context)
    if txt == BTN_ADMIN:
        return await show_admin_menu(update, context)

    u = await _ensure_approved(update)
    if not u:
        return

    mode = _awaiting_input.pop(tg_id, None)
    if mode == "curl":
        try:
            await update.message.delete()
        except Exception:
            pass
        if txt.lstrip().startswith("[") or txt.lstrip().startswith("{"):
            ok, msg = import_cookies_json(u.id, txt)
        else:
            ok, msg = import_curl_command(u.id, txt)
        await update.effective_chat.send_message(f"{'✅' if ok else '❌'} {msg}")
        return

    if mode == "times":
        parts = txt.replace(",", " ").split()
        valid: list[str] = []
        for p in parts[:3]:
            try:
                hh, mm = map(int, p.split(":"))
                if 0 <= hh <= 23 and 0 <= mm <= 59:
                    f = f"{hh:02d}:{mm:02d}"
                    if f not in valid:
                        valid.append(f)
            except Exception:
                pass
        if not valid:
            await update.message.reply_text("❌ Invalid times. Example: `08:30 13:45 18:15`", parse_mode="Markdown")
            return
        u.schedule_times = sorted(valid)
        upsert_user(u)
        await update.message.reply_text(
            f"✅ Updated daily times to: <b>{', '.join(u.schedule_times)}</b> ({TIMEZONE})",
            parse_mode="HTML",
        )
        return

    await update.message.reply_text(
        "Use the menu buttons below to navigate.",
        reply_markup=_main_keyboard(is_admin=_is_admin_tg(tg_id) or u.is_admin),
    )


async def start_telegram_bot(hooks: dict[str, Callable[..., Coroutine[Any, Any, Any]]]) -> None:
    global _app, _hooks
    _hooks = hooks
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        logger.info("TELEGRAM_BOT_TOKEN not set; Telegram bot polling disabled.")
        return

    _app = Application.builder().token(token).build()
    _app.add_handler(CommandHandler("start", cmd_start))
    _app.add_handler(CommandHandler("status", show_status))
    _app.add_handler(CommandHandler("run", run_now_cmd))
    _app.add_handler(CommandHandler("schedule", show_schedule_menu))
    _app.add_handler(CommandHandler("login", show_login_menu))
    _app.add_handler(CommandHandler("server", show_server_status))
    _app.add_handler(CommandHandler("admin", show_admin_menu))
    _app.add_handler(CallbackQueryHandler(handle_callback))
    _app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    _app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    await _app.initialize()
    await _app.start()
    await _app.updater.start_polling(drop_pending_updates=True)
    logger.info("Dedicated Telegram bot polling started.")


async def stop_telegram_bot() -> None:
    global _app
    if _app is not None:
        try:
            await _app.updater.stop()
            await _app.stop()
            await _app.shutdown()
        except Exception:
            pass
        _app = None
