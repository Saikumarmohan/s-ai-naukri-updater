import asyncio
import logging
import os
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from playwright.async_api import async_playwright

from .config import STORAGE_STATE_FILE, TIMEZONE, load_settings, save_settings
from .naukri_bot import USER_AGENT, _is_logged_in

logger = logging.getLogger("naukri-updater.reauth")

NAUKRI_LOGIN_URL = "https://www.naukri.com/nlogin/login"
DISPLAY = ":99"
VNC_PORT = 5900
NOVNC_PORT = 6080


class ReauthManager:
    """Manages an on-demand Xvfb + x11vnc + websockify + headed Chromium session."""

    def __init__(self) -> None:
        self._procs: list[subprocess.Popen] = []
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._active = False
        self._timeout_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def mode(self) -> str:
        return "live" if sys.platform == "win32" else "novnc"

    async def start(self) -> tuple[bool, str]:
        async with self._lock:
            if self._active:
                return True, "Re-auth browser session is already running."

            env = os.environ.copy()

            try:
                if sys.platform != "win32":
                    env["DISPLAY"] = DISPLAY
                    xvfb = subprocess.Popen(
                        ["Xvfb", DISPLAY, "-screen", "0", "1280x800x24", "-ac"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self._procs.append(xvfb)
                    await asyncio.sleep(0.8)

                    fluxbox = subprocess.Popen(
                        ["fluxbox"],
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self._procs.append(fluxbox)
                    await asyncio.sleep(0.4)

                    x11vnc = subprocess.Popen(
                        [
                            "x11vnc",
                            "-display",
                            DISPLAY,
                            "-nopw",
                            "-listen",
                            "127.0.0.1",
                            "-rfbport",
                            str(VNC_PORT),
                            "-forever",
                            "-shared",
                        ],
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self._procs.append(x11vnc)

                    websockify = subprocess.Popen(
                        [
                            "websockify",
                            "--web=/usr/share/novnc",
                            f"127.0.0.1:{NOVNC_PORT}",
                            f"127.0.0.1:{VNC_PORT}",
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self._procs.append(websockify)
                    await asyncio.sleep(0.8)

                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(
                    headless=False,
                    env=env,
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-blink-features=AutomationControlled",
                        "--start-maximized",
                    ],
                )
                self._context = await self._browser.new_context(
                    user_agent=USER_AGENT,
                    viewport={"width": 1260, "height": 760},
                    locale="en-IN",
                    timezone_id=TIMEZONE,
                )
                await self._context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                self._page = await self._context.new_page()
                await self._page.goto(NAUKRI_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)

                self._active = True
                self._timeout_task = asyncio.create_task(self._auto_expire())
                msg = (
                    "Live browser screen started below. Log in to Naukri, then click Save Session & Close."
                    if self.mode == "live"
                    else "Re-auth browser started."
                )
                return True, msg
            except Exception as exc:
                logger.exception("Failed to start re-auth session")
                await self._cleanup_locked()
                return False, f"Failed to start re-auth browser: {exc}"

    async def _auto_expire(self) -> None:
        try:
            await asyncio.sleep(600)  # 10 min safety timeout
            if self._active:
                logger.info("Auto-stopping idle re-auth session after 10 minutes")
                await self.stop()
        except asyncio.CancelledError:
            pass

    async def save_and_stop(self) -> tuple[bool, str]:
        async with self._lock:
            if not self._active or not self._context or not self._page:
                return False, "No active re-auth session."

            try:
                # Check if logged in; if still on login page, try navigating to profile to verify
                logged_in, profile_name = await _is_logged_in(self._page)
                if not logged_in:
                    try:
                        await self._page.goto("https://www.naukri.com/mnjuser/profile", wait_until="domcontentloaded", timeout=20000)
                        await self._page.wait_for_timeout(2500)
                        logged_in, profile_name = await _is_logged_in(self._page)
                    except Exception:
                        pass

                STORAGE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
                await self._context.storage_state(path=str(STORAGE_STATE_FILE))

                s = load_settings()
                s.last_auth_checked_at = datetime.now(ZoneInfo(TIMEZONE)).isoformat(timespec="seconds")
                s.last_auth_status = "valid" if logged_in else "unknown"
                if profile_name:
                    s.last_profile_name = profile_name
                save_settings(s)

                msg = (
                    f"Session saved and verified ({profile_name})."
                    if logged_in and profile_name
                    else ("Session saved and verified." if logged_in else "Session saved, but login could not be confirmed yet — click Test Session to verify.")
                )
                return True, msg
            except Exception as exc:
                logger.exception("Failed to save re-auth session")
                return False, f"Error saving session: {exc}"
            finally:
                await self._cleanup_locked()

    async def screenshot_jpeg(self) -> bytes | None:
        if not self._active or self._page is None:
            return None
        try:
            return await self._page.screenshot(type="jpeg", quality=65)
        except Exception:
            return None

    async def handle_input(self, event: dict) -> None:
        if not self._active or self._page is None:
            return
        try:
            kind = event.get("type")
            if kind == "click":
                await self._page.mouse.click(float(event["x"]), float(event["y"]))
            elif kind == "type":
                await self._page.keyboard.type(str(event["text"]))
            elif kind == "key":
                await self._page.keyboard.press(str(event["key"]))
            elif kind == "wheel":
                await self._page.mouse.wheel(float(event.get("dx", 0)), float(event.get("dy", 0)))
        except Exception as exc:
            logger.debug("Input event failed: %s", exc)

    async def stop(self) -> None:
        async with self._lock:
            await self._cleanup_locked()

    async def _cleanup_locked(self) -> None:
        self._active = False
        if self._timeout_task:
            self._timeout_task.cancel()
            self._timeout_task = None

        for obj, method in [(self._browser, "close"), (self._pw, "stop")]:
            if obj is not None:
                try:
                    await getattr(obj, method)()
                except Exception:
                    pass
        self._page = None
        self._context = None
        self._browser = None
        self._pw = None

        for proc in reversed(self._procs):
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._procs.clear()


reauth_manager = ReauthManager()
