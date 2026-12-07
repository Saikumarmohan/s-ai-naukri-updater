# S_AI — Self-Hosted Naukri Daily Resume Updater

A lightweight, multi-user, self-hosted automation service that keeps Naukri.com profiles fresh by automatically re-uploading resumes on a daily schedule — featuring a **Material UI (MUI) dark dashboard**, a **dedicated Telegram bot with admin approval**, **at-rest encryption**, **power-cut catch-up**, and **interactive live-browser re-authentication**.

---

## ✨ Features

* **Multi-User & Admin-Gated Telegram Bot:**
  * Friends can message your Telegram bot to upload their resume (`.pdf`, `.doc`, `.docx`), configure up to **3 daily update times**, trigger `/run`, and check `/status`.
  * **Allowlist Security:** New users are held in a pending state until the admin approves them via 1-tap Telegram inline buttons (`Approve` / `Reject`) or the web dashboard.
  * **Easy Navigation Menu:** Persistent bottom keyboard buttons (`📊 My Status`, `▶️ Run Now`, `📄 Upload Resume`, `⏰ Schedule`, `🔐 Login / Refresh`, `🖥 Server Status`).
* **Encryption at Rest (`Fernet` AES-128-CBC + HMAC-SHA256):**
  * Naukri session cookies (`storage_state.json`), uploaded resumes, and confirmation screenshots are encrypted on disk using `ENCRYPTION_KEY` (or an auto-generated `.master.key`).
  * Resumes are decrypted into an ephemeral temp file only for the ~20-second upload and deleted immediately afterward.
* **No Plaintext Passwords & Akamai-Safe:**
  * Uses headed Chromium inside an ephemeral `Xvfb` display during uploads (avoiding headless-shell bot blocks) and persists encrypted session cookies.
  * **3 Easy Re-Auth Options:**
    1. **In-Browser Live Screen (`/ws/live-screen`):** Interactive Playwright stream inside the UI (supports OTP, Google login, and CAPTCHAs).
    2. **1-Tap Public Re-Auth Link (Optional):** 5-minute single-use 256-bit signed URL (`/reauth/<token>`) isolated by host-guard middleware (`403` on all admin/API routes).
    3. **DevTools cURL / Cookie-Editor JSON Paste:** Paste `Copy as cURL (bash)` in the UI or Telegram (auto-deletes the message in Telegram).
* **Power-Cut & Downtime Resilient:**
  * Tracks completed daily slots per user; if the server was offline when a scheduled slot passed, it automatically runs a catch-up upload on startup.
* **Low-Memory Serialized Execution:**
  * Idle footprint is ~50–65 MiB RAM. A single `asyncio.Queue` + `browser_lock` ensures **at most 1 Chromium instance** runs at any time regardless of user count.
* **Notifications:**
  * Sends Telegram confirmation **with screenshot** (and optional HTML email with screenshot attachment) on upload success, failure, or session expiry.

---

## 🏗 Architecture

```text
┌───────────────────────────┐       ┌──────────────────────────────────────────────┐
│   Admin (LAN / Tailscale) │──────▶│  FastAPI + Uvicorn (:8095)                   │
│   MUI Dark Dashboard      │       │  • /api/dashboard, /api/users/*              │
└───────────────────────────┘       │  • Host Guard (403 on public host admin)     │
                                    ├──────────────────────────────────────────────┤
┌───────────────────────────┐       │  Telegram Bot (python-telegram-bot polling)  │
│   Approved Friends (TG)   │◀─────▶│  • Admin Allowlist + Persistent Menu         │
└───────────────────────────┘       │  • Sends resume + receives status/screenshots│
                                    ├──────────────────────────────────────────────┤
┌───────────────────────────┐       │  30s Scheduler + Serialized Browser Queue    │
│   1-Time Public Re-Auth   │──────▶│  • Up to 3 slots/day + Missed-run catch-up   │
│   (/reauth/<256-bit-tok>) │       │  • Max 1 Chromium + Xvfb at a time           │
└───────────────────────────┘       ├──────────────────────────────────────────────┤
                                    │  Encrypted Storage (/data/users/<id>/)       │
                                    │  • storage_state.json, resumes, screenshots  │
                                    └──────────────────────────────────────────────┘
```

---

## 🚀 Quick Start (Docker Compose)

1. **Clone the repository:**
   ```bash
   git clone https://github.com/Saikumarmohan/s-ai-naukri-updater.git
   cd s-ai-naukri-updater
   ```

2. **Create `.env` from `.env.example`:**
   ```bash
   cp .env.example .env
   ```

   | Variable | Description |
   | :--- | :--- |
   | `TZ` | Timezone for schedules (default: `Asia/Kolkata`) |
   | `DISABLE_AUTH` | `true` for trusted LAN/Tailscale; `false` to require web login |
   | `APP_USERNAME` / `APP_PASSWORD` | Web UI credentials when `DISABLE_AUTH=false` |
   | `ENCRYPTION_KEY` | Optional Fernet key / passphrase for at-rest encryption (auto-generated if blank) |
   | `TELEGRAM_BOT_TOKEN` | Dedicated bot token from `@BotFather` |
   | `ADMIN_TELEGRAM_ID` | Your numeric Telegram user ID (from `@userinfobot`) for admin approval |
   | `PUBLIC_REAUTH_ENABLED` | `true` to enable 5-minute single-use login links for Telegram users |
   | `PUBLIC_REAUTH_BASE_URL` | Public HTTPS URL for login links (e.g. `https://auth.yourdomain.com`) |
   | `PUBLIC_REAUTH_HOST` | Hostname to lock down to `/reauth/*` only (blocks all admin routes with `403`) |
   | `SMTP_*` / `ALERT_EMAIL_TO` | Optional global SMTP settings for HTML email alerts |

3. **Build and start:**
   ```bash
   docker compose up -d --build
   ```

4. **Open the dashboard:**
   * Visit `http://localhost:8095` (or your server's LAN/Tailscale IP).
   * Message `/start` to your Telegram bot to link your admin account.

---

## 🌐 Optional: 1-Tap Public Re-Auth Setup (Cloudflare Tunnel)

If you want approved Telegram users to log into Naukri via a **5-minute single-use link** without giving them VPN/LAN access:

1. **Create a Cloudflare Tunnel (`cloudflared`)** on your server and add a public hostname (e.g., `auth.yourdomain.com`) pointing to `http://<container-ip>:8096` (the dedicated ephemeral re-auth port).
2. **Set these variables in `.env`:**
   ```env
   PUBLIC_REAUTH_ENABLED=true
   PUBLIC_REAUTH_BASE_URL=https://auth.yourdomain.com
   PUBLIC_REAUTH_HOST=auth.yourdomain.com
   ```
3. **Restart the container:**
   ```bash
   docker compose up -d
   ```
4. **How it stays isolated (Ephemeral Listener):** Port `8096` is **closed** when idle. It only starts for **5 minutes** when an approved Telegram user requests a login link (and shuts down immediately after saving or cancelling). It exposes only `/reauth/<256-bit-token>` and `/ws/live-screen` — your Admin Dashboard on `:8095` is never reachable from the tunnel.

*(If you prefer zero public exposure, leave `PUBLIC_REAUTH_BASE_URL` blank and use the **Paste cURL / Cookies JSON** option in Telegram.)*

---

## ⚠️ Disclaimer

This project is intended for **personal and educational self-hosted automation**. Use responsibly and in accordance with Naukri.com's Terms of Service.

## 📄 License

[MIT](LICENSE)
