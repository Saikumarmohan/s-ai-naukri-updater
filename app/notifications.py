import asyncio
import logging
import smtplib
from email.message import EmailMessage
import httpx

from .config import (
    APP_BASE_URL,
    PUBLIC_REAUTH_BASE_URL,
    PUBLIC_REAUTH_ENABLED,
    UserProfile,
    get_user,
    read_screenshot_bytes,
)

logger = logging.getLogger("naukri-updater.notifications")


async def send_telegram(
    text: str,
    user: UserProfile,
    photo_bytes: bytes | None = None,
) -> tuple[bool, str]:
    token = (user.telegram_bot_token or "").strip()
    chat_id = (user.telegram_chat_id or "").strip()
    if not token or not chat_id:
        return False, "Telegram bot token or chat ID not configured"

    base = f"https://api.telegram.org/bot{token}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            if photo_bytes:
                resp = await client.post(
                    f"{base}/sendPhoto",
                    data={"chat_id": chat_id, "caption": text[:1024], "parse_mode": "HTML"},
                    files={"photo": ("latest.png", photo_bytes, "image/png")},
                )
            else:
                resp = await client.post(
                    f"{base}/sendMessage",
                    json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
                )
        if resp.status_code == 200 and resp.json().get("ok"):
            return True, "Telegram sent"
        return False, f"Telegram API error ({resp.status_code}): {resp.text}"
    except Exception as exc:
        logger.exception("Failed to send Telegram message")
        return False, str(exc)


def _send_email_sync(
    subject: str,
    body_text: str,
    user: UserProfile,
    *,
    body_html: str | None = None,
    attachment_bytes: bytes | None = None,
) -> tuple[bool, str]:
    if not user.smtp_host or not user.smtp_user or not user.smtp_pass or not user.alert_email_to:
        return False, "SMTP settings incomplete"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user.smtp_user
    msg["To"] = user.alert_email_to
    msg.set_content(body_text)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    if attachment_bytes:
        msg.add_attachment(
            attachment_bytes,
            maintype="image",
            subtype="png",
            filename="latest.png",
        )

    try:
        if user.smtp_port == 465:
            with smtplib.SMTP_SSL(user.smtp_host, user.smtp_port, timeout=20) as server:
                server.login(user.smtp_user, user.smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(user.smtp_host, user.smtp_port, timeout=20) as server:
                server.starttls()
                server.login(user.smtp_user, user.smtp_pass)
                server.send_message(msg)
        return True, "Email sent"
    except Exception as exc:
        logger.exception("Failed to send email")
        return False, str(exc)


async def send_email(
    subject: str,
    body: str,
    user: UserProfile,
    *,
    body_html: str | None = None,
    attachment_bytes: bytes | None = None,
) -> tuple[bool, str]:
    return await asyncio.to_thread(
        _send_email_sync,
        subject,
        body,
        user,
        body_html=body_html,
        attachment_bytes=attachment_bytes,
    )


async def notify_alert(
    user_id: str,
    title: str,
    message: str,
    *,
    is_auth_issue: bool = False,
    is_success: bool = False,
    include_screenshot: bool = False,
) -> None:
    user = get_user(user_id, with_env_fallback=True)
    if not user:
        return

    photo_bytes = read_screenshot_bytes(user_id) if include_screenshot else None
    header = f"[{user.name}] {title}"
    reauth_url = PUBLIC_REAUTH_BASE_URL if (PUBLIC_REAUTH_ENABLED and PUBLIC_REAUTH_BASE_URL) else APP_BASE_URL
    reauth_hint = "\n\nTap 🔐 Login / Refresh in Telegram to re-authenticate." if is_auth_issue else ""
    tg_text = f"<b>{header}</b>\n{message}{reauth_hint}"

    tg_ok, tg_msg = await send_telegram(tg_text, user=user, photo_bytes=photo_bytes)
    if not tg_ok:
        logger.warning("[%s] Telegram notify skipped/failed: %s", user.id, tg_msg)

    if user.smtp_host and user.alert_email_to:
        color = "#16a34a" if is_success else ("#d97706" if is_auth_issue else "#dc2626")
        email_body = f"{header}\n\n{message}{reauth_hint}\n"
        reauth_btn = (
            f'<p style="margin-top:16px;"><a href="{reauth_url}" '
            f'style="background:#2563eb;color:#fff;padding:10px 16px;border-radius:8px;text-decoration:none;font-weight:600;">'
            f'Open Naukri Updater</a></p>'
            if is_auth_issue
            else ""
        )
        email_html = f"""
        <div style="font-family:system-ui,-apple-system,sans-serif;max-width:520px;margin:0 auto;padding:20px;border:1px solid #e2e8f0;border-radius:12px;">
          <h2 style="margin:0 0 10px;color:{color};">{header}</h2>
          <p style="white-space:pre-line;color:#334155;line-height:1.5;">{message}</p>
          {reauth_btn}
        </div>
        """
        em_ok, em_msg = await send_email(
            f"[Naukri Updater] {header}",
            email_body,
            user=user,
            body_html=email_html,
            attachment_bytes=photo_bytes,
        )
        if not em_ok:
            logger.warning("[%s] Email notify skipped/failed: %s", user.id, em_msg)
