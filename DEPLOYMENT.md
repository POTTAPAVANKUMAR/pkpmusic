# PKPMusic Server Deployment & Configuration

This document contains all the necessary configuration, credentials, and steps for deploying and managing the PKPMusic backend on the Raspberry Pi.

## 1. Cloudflare Tunnel Configuration

The Raspberry Pi runs a Cloudflare tunnel (`cloudflared`) to expose the local services to the internet securely without port forwarding.

**Configuration File Location:** `/etc/cloudflared/config.yml`

**Current `ingress` Rules:**
```yaml
ingress:
  - hostname: pottapk.win
    service: http://localhost:3000
  - hostname: app.pottapk.win
    service: http://localhost:8080
  - hostname: api.pottapk.win
    service: http://localhost:5000
  - hostname: cloud.pottapk.win
    service: http://localhost:80
  - hostname: pkpmusic.pottapk.win
    service: http://localhost:8000
  - hostname: postgresql.pottapk.win
    service: http://localhost:5050
  - hostname: portainer.pottapk.win
    service: http://localhost:9000
  - service: http_status:404
```

**To update the tunnel configuration:**
1. SSH into the Raspberry Pi.
2. Edit the file using `sudo nano /etc/cloudflared/config.yml` (or use the `sudo tee` command from previous chats).
3. Restart the tunnel: `sudo systemctl restart cloudflared`.

## 2. Configuration (`.env`)

All secrets live in a `.env` file next to `docker-compose.yml` on the Pi. It is git-ignored and
excluded from the rsync below, so it survives deploys. Start from the template:

```bash
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # paste as SECRET_KEY
```

| Variable | Purpose |
| --- | --- |
| `SECRET_KEY` | **Required.** Signs login tokens. Keep it stable; changing it signs everyone out. |
| `POSTGRES_PASSWORD` | **Required.** For an existing database keep the password it was created with. |
| `PGADMIN_PASSWORD` | **Required.** pgAdmin is reachable through the tunnel, so use a strong one. |
| `ADMIN_EMAILS` | Comma-separated accounts allowed into Server Hub / File Explorer / ML admin. Empty means user id 1. |
| `CORS_ORIGINS` | Optional browser origin allow-list (default `*`). |
| `SMTP_*` | Optional. Without it, password-reset codes are only written to the API logs. |

> **Upgrading from the previous version:** the old code had a hard-coded JWT secret. After you set
> `SECRET_KEY`, every user signs in once more. All `/admin/*` endpoints now need an admin account's
> token. Before this change they were open to anyone on the internet.

## 3. Docker Services (docker-compose.yml)

| Service | Port | Notes |
| --- | --- | --- |
| `api` | 8000 | FastAPI backend. Single worker by design (chat sockets and caches are in-process). Health check: `GET /health`. |
| `db` | 5432 (internal) | PostgreSQL 15. The API waits for it to be healthy. |
| `web` | 3001 | Angular web app, built from source inside Docker and served by nginx. |
| `pgadmin` | 5050 | Database GUI. |
| `dozzle` | 8888 | Container log viewer. |

### Deployment Commands

```bash
# From your laptop, sync code to the Pi (.env on the Pi is preserved)
rsync -avz --exclude='__pycache__' --exclude='venv' --exclude='.env' --exclude='node_modules' \
  --exclude='dist' --exclude='*.db' \
  backend web docker-compose.yml .env.example pavankumarpotta@192.168.1.151:~/pkpmusic-backend/

# On the Pi: rebuild and restart. --pull also picks up the latest yt-dlp,
# which matters because YouTube changes break old versions every few weeks.
ssh pavankumarpotta@192.168.1.151 "cd ~/pkpmusic-backend && docker compose build --pull && docker compose up -d"
```

If tracks start failing with "This track is unavailable right now", rebuild the `api` image
(`docker compose build --pull --no-cache api && docker compose up -d api`) to update yt-dlp.

**Live logs:** `docker compose logs -f api`

### Database migrations

New columns and indexes are added automatically at API startup (`app/db/migrations.py`), so you
no longer need manual `ALTER TABLE` commands after an upgrade.

## 4. Database access

- PostgreSQL runs in the `db` container. Connect from inside the Docker network with host `db`,
  port `5432`, user/database from `.env`.
- pgAdmin: `https://postgresql.pottapk.win`. Log in with `PGADMIN_EMAIL` / `PGADMIN_PASSWORD`
  from `.env`, then add a server with host `db` and the Postgres credentials from `.env`.

## 5. Running tests

```bash
cd backend
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

Tests use a temporary SQLite database and stub out YouTube, so they run offline.

## 6. Troubleshooting

- **401 errors everywhere after deploy:** `SECRET_KEY` changed or isn't set. Sign in again.
- **403 on Server Hub / AI Analytics:** your account isn't an admin. Add its email to `ADMIN_EMAILS`.
- **API unhealthy:** `docker compose ps` and `curl localhost:8000/health` (reports DB connectivity).
