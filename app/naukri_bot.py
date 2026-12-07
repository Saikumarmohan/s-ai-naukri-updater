import asyncio
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from playwright.async_api import Page, async_playwright

from .config import (
    TIMEZONE,
    get_user,
    read_storage_state,
    save_encrypted_screenshot,
    upsert_user,
    write_storage_state,
)

logger = logging.getLogger("naukri-updater.bot")

NAUKRI_PROFILE_URL = "https://www.naukri.com/mnjuser/profile"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)

LOW_MEM_CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--no-first-run",
    "--renderer-process-limit=2",
    "--js-flags=--max-old-space-size=192",
]


def _now_iso() -> str:
    return datetime.now(ZoneInfo(TIMEZONE)).isoformat(timespec="seconds")


def has_saved_session(user_id: str) -> bool:
    state = read_storage_state(user_id)
    return bool(state and state.get("cookies"))


def import_cookies_json(user_id: str, raw_json: str) -> tuple[bool, str]:
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        return False, f"Invalid JSON: {exc}"

    if isinstance(parsed, dict) and "cookies" in parsed:
        cookies = parsed["cookies"]
        origins = parsed.get("origins", [])
    elif isinstance(parsed, list):
        cookies = parsed
        origins = []
    else:
        return False, "Expected a JSON array of cookies or a Playwright storage_state object."

    normalized = []
    same_site_map = {
        "strict": "Strict",
        "lax": "Lax",
        "none": "None",
        "no_restriction": "None",
        "unspecified": "Lax",
    }
    for c in cookies:
        if not isinstance(c, dict) or "name" not in c or "value" not in c:
            continue
        domain = c.get("domain", ".naukri.com")
        same_site_raw = str(c.get("sameSite", "Lax")).lower()
        same_site = same_site_map.get(same_site_raw, "Lax")
        item: dict[str, Any] = {
            "name": str(c["name"]),
            "value": str(c["value"]),
            "domain": domain,
            "path": c.get("path", "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", True)),
            "sameSite": same_site,
        }
        exp = c.get("expires") or c.get("expirationDate")
        if isinstance(exp, (int, float)) and exp > 0:
            item["expires"] = float(exp)
        normalized.append(item)

    if not normalized:
        return False, "No valid cookies found in JSON."

    write_storage_state(user_id, {"cookies": normalized, "origins": origins})
    return True, f"Imported {len(normalized)} cookies (encrypted at rest)."


def import_curl_command(user_id: str, curl_text: str) -> tuple[bool, str]:
    cleaned = re.sub(r"\\\r?\n", " ", curl_text).strip()
    if not cleaned:
        return False, "Empty cURL command."

    cookie_str = ""
    bearer_token = ""

    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        tokens = []

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-b", "--cookie") and i + 1 < len(tokens):
            cookie_str = tokens[i + 1]
            i += 2
            continue
        if tok in ("-H", "--header") and i + 1 < len(tokens):
            hdr = tokens[i + 1]
            if ":" in hdr:
                k, v = hdr.split(":", 1)
                if k.strip().lower() == "cookie":
                    cookie_str = v.strip()
                elif k.strip().lower() == "authorization" and v.strip().lower().startswith("bearer "):
                    bearer_token = v.strip()[7:].strip()
            i += 2
            continue
        i += 1

    if not cookie_str:
        m = re.search(r"(?:-b|--cookie)\s+['\"]([^'\"]+)['\"]", cleaned)
        if m:
            cookie_str = m.group(1)

    if not cookie_str and not bearer_token:
        return False, "Could not find cookies (-b / Cookie header) in the cURL command."

    cookies = []
    seen = set()
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        seen.add(name)
        cookies.append({
            "name": name,
            "value": value,
            "domain": ".naukri.com",
            "path": "/",
            "httpOnly": False,
            "secure": True,
            "sameSite": "Lax",
        })

    if bearer_token and "nauk_at" not in seen:
        cookies.append({
            "name": "nauk_at",
            "value": bearer_token,
            "domain": ".naukri.com",
            "path": "/",
            "httpOnly": False,
            "secure": True,
            "sameSite": "Lax",
        })

    if not cookies:
        return False, "No valid cookies parsed from cURL command."

    write_storage_state(user_id, {"cookies": cookies, "origins": []})
    return True, f"Imported {len(cookies)} cookies from cURL (encrypted at rest)."


async def is_logged_in(page: Page) -> tuple[bool, str | None]:
    url = page.url.lower()
    if "nlogin" in url or "/login" in url:
        return False, None

    profile_selectors = [
        "#attachCV",
        "input[type='file']",
        ".fullname",
        ".user-details",
        "[class*='profileSummary']",
        "text=/Resume Headline/i",
    ]
    for sel in profile_selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                name = None
                try:
                    name_loc = page.locator(".fullname, .user-name, [class*='name']").first
                    if await name_loc.count() > 0:
                        txt = (await name_loc.inner_text()).strip()
                        if txt and len(txt) < 80:
                            name = txt
                except Exception:
                    pass
                return True, name
        except Exception:
            continue

    try:
        login_btn = page.locator("button:has-text('Login'), input[placeholder*='Email ID' i]").first
        if await login_btn.count() > 0 and await login_btn.is_visible():
            return False, None
    except Exception:
        pass

    return False, None


async def _new_stealth_context(playwright, storage_state_dict: dict[str, Any] | None = None):
    xvfb = None
    env = os.environ.copy()
    if sys.platform != "win32":
        xvfb = subprocess.Popen(
            ["Xvfb", ":97", "-screen", "0", "1366x768x24", "-ac"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        await asyncio.sleep(0.7)
        env["DISPLAY"] = ":97"

    try:
        browser = await playwright.chromium.launch(
            headless=False,
            env=env,
            args=LOW_MEM_CHROMIUM_ARGS,
        )
        kwargs: dict[str, Any] = {
            "user_agent": USER_AGENT,
            "viewport": {"width": 1366, "height": 768},
            "locale": "en-IN",
            "timezone_id": TIMEZONE,
        }
        if storage_state_dict:
            kwargs["storage_state"] = storage_state_dict
        context = await browser.new_context(**kwargs)
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        return browser, context, xvfb
    except Exception:
        _stop_xvfb(xvfb)
        raise


def _stop_xvfb(xvfb: subprocess.Popen | None) -> None:
    if xvfb is None:
        return
    try:
        xvfb.terminate()
        xvfb.wait(timeout=3)
    except Exception:
        try:
            xvfb.kill()
        except Exception:
            pass


async def test_session(user_id: str) -> dict[str, Any]:
    u = get_user(user_id)
    if not u:
        return {"ok": False, "status": "error", "message": "User not found."}

    state = read_storage_state(user_id)
    if not state or not state.get("cookies"):
        u.last_auth_status = "expired"
        u.last_auth_checked_at = _now_iso()
        upsert_user(u)
        return {"ok": False, "status": "auth_required", "message": "No saved Naukri session found."}

    async with async_playwright() as p:
        browser, context, xvfb = await _new_stealth_context(p, state)
        try:
            page = await context.new_page()
            await page.goto(NAUKRI_PROFILE_URL, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(4000)
            logged_in, profile_name = await is_logged_in(page)
            png_bytes = await page.screenshot(full_page=False)
            save_encrypted_screenshot(user_id, png_bytes)

            u = get_user(user_id) or u
            u.last_auth_checked_at = _now_iso()
            if logged_in:
                u.last_auth_status = "valid"
                if profile_name:
                    u.last_profile_name = profile_name
                new_state = await context.storage_state()
                write_storage_state(user_id, new_state)
                upsert_user(u)
                return {
                    "ok": True,
                    "status": "valid",
                    "profile_name": profile_name,
                    "message": "Naukri session is active.",
                }
            else:
                u.last_auth_status = "expired"
                upsert_user(u)
                return {
                    "ok": False,
                    "status": "auth_required",
                    "message": "Naukri session expired or redirected to login.",
                }
        except Exception as exc:
            logger.exception("[%s] Error testing Naukri session", user_id)
            return {"ok": False, "status": "error", "message": str(exc)}
        finally:
            await browser.close()
            _stop_xvfb(xvfb)


async def upload_resume(user_id: str, resume_path: Path) -> dict[str, Any]:
    if not resume_path.exists():
        return {"ok": False, "status": "error", "message": f"Resume file missing: {resume_path.name}"}

    state = read_storage_state(user_id)
    if not state or not state.get("cookies"):
        return {"ok": False, "status": "auth_required", "message": "No saved Naukri session. Please authenticate first."}

    async with async_playwright() as p:
        browser, context, xvfb = await _new_stealth_context(p, state)
        try:
            page = await context.new_page()
            await page.goto(NAUKRI_PROFILE_URL, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(4000)

            logged_in, profile_name = await is_logged_in(page)
            if not logged_in:
                save_encrypted_screenshot(user_id, await page.screenshot(full_page=False))
                u = get_user(user_id)
                if u:
                    u.last_auth_status = "expired"
                    u.last_auth_checked_at = _now_iso()
                    upsert_user(u)
                return {
                    "ok": False,
                    "status": "auth_required",
                    "message": "Naukri session expired. Re-authentication required.",
                }

            file_input = None
            for selector in ["#attachCV", "input[type='file'][id*='attach' i]", "input[type='file']"]:
                loc = page.locator(selector).first
                if await loc.count() > 0:
                    file_input = loc
                    break

            if file_input is None:
                for btn_sel in ["input[value*='Update resume' i]", "button:has-text('Update resume')", "a:has-text('Update resume')"]:
                    btn = page.locator(btn_sel).first
                    if await btn.count() > 0:
                        await btn.click()
                        await page.wait_for_timeout(1500)
                        loc = page.locator("input[type='file']").first
                        if await loc.count() > 0:
                            file_input = loc
                            break

            if file_input is None:
                save_encrypted_screenshot(user_id, await page.screenshot(full_page=False))
                return {
                    "ok": False,
                    "status": "error",
                    "message": "Could not find resume upload input (#attachCV) on Naukri profile page.",
                }

            upload_ok = False
            upload_msg = "Resume uploaded."

            async def _wait_for_upload_response():
                try:
                    resp = await page.wait_for_response(
                        lambda r: ("fileupload" in r.url.lower() or "resume" in r.url.lower() or "attach" in r.url.lower())
                        and r.request.method in ("POST", "PUT"),
                        timeout=20000,
                    )
                    return resp.status
                except Exception:
                    return None

            resp_task = asyncio.create_task(_wait_for_upload_response())
            await file_input.set_input_files(str(resume_path))
            resp_status = await resp_task
            await page.wait_for_timeout(3000)

            success_patterns = [
                "text=/Resume has been successfully uploaded/i",
                "text=/successfully uploaded/i",
                "text=/Resume updated/i",
            ]
            for pat in success_patterns:
                try:
                    if await page.locator(pat).first.count() > 0:
                        upload_ok = True
                        upload_msg = (await page.locator(pat).first.inner_text()).strip()
                        break
                except Exception:
                    pass

            if not upload_ok and resp_status and 200 <= resp_status < 300:
                upload_ok = True
                upload_msg = f"Resume uploaded (HTTP {resp_status})."

            save_encrypted_screenshot(user_id, await page.screenshot(full_page=False))
            write_storage_state(user_id, await context.storage_state())

            u = get_user(user_id)
            if u:
                u.last_auth_status = "valid"
                u.last_auth_checked_at = _now_iso()
                if profile_name:
                    u.last_profile_name = profile_name
                upsert_user(u)

            if upload_ok:
                return {"ok": True, "status": "success", "profile_name": profile_name, "message": upload_msg}
            return {
                "ok": False,
                "status": "error",
                "message": "File was submitted, but no upload confirmation was detected. Check screenshot.",
            }
        except Exception as exc:
            logger.exception("[%s] Error uploading resume to Naukri", user_id)
            return {"ok": False, "status": "error", "message": str(exc)}
        finally:
            await browser.close()
            _stop_xvfb(xvfb)
