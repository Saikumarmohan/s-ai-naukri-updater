# Naukri Daily Resume Updater

Lightweight self-hosted tool to re-upload your resume to Naukri.com once daily to keep your profile fresh.

## Features
- **On/Off Daily Schedule** (IST timezone + configurable random jitter)
- **Web UI** to upload/replace your resume (`.pdf`, `.doc`, `.docx`), trigger manual runs, and view confirmation screenshots
- **Easy Re-Auth (On-Demand Live Browser via noVNC)** — spins up Chromium + noVNC only when you click **Re-Auth in Live Browser**, so idle RAM stays minimal
- **Cookie JSON Import** fallback (Cookie-Editor)
- **Telegram & Email Alerts** when your Naukri session expires or an upload fails
- **Built-in Login** for Tailscale/LAN access (`http://naukri.lan` / `http://192.168.1.27:8095`)

## Homelab Deployment (`CT 108`)
1. Copy `.env.example` to `.env` and set `APP_PASSWORD`, `SECRET_KEY`, and notification credentials.
2. Run `docker compose up -d --build`.
