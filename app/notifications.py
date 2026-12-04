import asyncio
import logging
import smtplib
from email.message import EmailMessage
from pathlib import Path
import httpx

from .config import APP_BASE_URL, AppSettings, load_settings

logger = logging.getLogger("naukri-updater.notifications")


async def send_telegram(
    text: str,
    settings: AppSettings | None = None,
    photo_path: Path | None = None,
) -> tuple[bool, str]:
    s = settings or load_settings()
    token = (s.telegram_bot_token or "").strip()
    chat_id = (s.telegram_chat_id or "").strip()
    if not token or not chat_id:
        return False, "Telegram bot token or chat ID not configured"

    base = f"https://api.telegram.org/bot{token}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            if photo_path and photo_path.exists():
                with photo_path.open("rb") as f:
                    resp = await client.post(
                        f"{base}/sendPhoto",
                        data={"chat_id": chat_id, "caption": text[:1024], "parse_mode": "HTML"},
                        files={"photo": (photo_path.name, f, "image/png")},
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
    s: AppSettings,
    *,
    body_html: str | None = None,
    attachment_path: Path | None = None,
) -> tuple[bool, str]:
    if not s.smtp_host or not s.smtp_user or not s.smtp_pass or not s.alert_email_to:
        return False, "SMTP settings incomplete"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = s.smtp_user
    msg["To"] = s.alert_email_to
    msg.set_content(body_text)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    if attachment_path and attachment_path.exists():
        msg.add_attachment(
            attachment_path.read_bytes(),
            maintype="image",
            subtype="png",
            filename=attachment_path.name,
        )

    try:
        if s.smtp_port == 465:
            with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=20) as server:
                server.login(s.smtp_user, s.smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as server:
                server.starttls()
                server.login(s.smtp_user, s.smtp_pass)
                server.send_message(msg)
        return True, "Email sent"
    except Exception as exc:
        logger.exception("Failed to send email")
        return False, str(exc)


async def send_email(
    subject: str,
    body: str,
    settings: AppSettings | None = None,
    *,
    body_html: str | None = None,
    attachment_path: Path | None = None,
) -> tuple[bool, str]:
    s = settings or load_settings()
    return await asyncio.to_thread(
        _send_email_sync,
        subject,
        body,
        s,
        body_html=body_html,
        attachment_path=attachment_path,
    )


async def notify_alert(
    title: str,
    message: str,
    *,
    is_auth_issue: bool = False,
    is_success: bool = False,
    screenshot_path: Path | None = None,
    settings: AppSettings | None = None,
) -> None:
    s = settings or load_settings()
    reauth_hint = f"\n\nRe-auth link (Tailscale/LAN): {APP_BASE_URL}" if is_auth_issue else ""
    tg_text = f"<b>{title}</b>\n{message}{reauth_hint}"

    tg_ok, tg_msg = await send_telegram(tg_text, settings=s, photo_path=screenshot_path)
    if not tg_ok:
        logger.warning("Telegram notify skipped/failed: %s", tg_msg)

    if s.smtp_host and s.alert_email_to:
        color = "#16a34a" if is_success else ("#d97706" if is_auth_issue else "#dc2626")
        email_body = f"{title}\n\n{message}{reauth_hint}\n"
        reauth_btn = (
            f'<p style="margin-top:16px;"><a href="{APP_BASE_URL}" '
            f'style="background:#2563eb;color:#fff;padding:10px 16px;border-radius:8px;text-decoration:none;font-weight:600;">'
            f'Open Naukri Updater</a></p>'
            if is_auth_issue
            else ""
        )
        email_html = f"""
        <div style="font-family:system-ui,-apple-system,sans-serif;max-width:520px;margin:0 auto;padding:20px;border:1px solid #e2e8f0;border-radius:12px;">
          <h2 style="margin:0 0 10px;color:{color};">{title}</h2>
          <p style="white-space:pre-line;color:#334155;line-height:1.5;">{message}</p>
          {reauth_btn}
        </div>
        """
        em_ok, em_msg = await send_email(
            f"[Naukri Updater] {title}",
            email_body,
            settings=s,
            body_html=email_html,
            attachment_path=screenshot_path,
        )
        if not em_ok:
            logger.warning("Email notify skipped/failed: %s", em_msg)
