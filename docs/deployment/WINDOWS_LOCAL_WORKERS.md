# Windows local workers (free development setup)

This runs QuantDinger's Celery worker and Celery Beat on a Windows PC using Docker Desktop. The API and PostgreSQL remain on Render.

## Safety and limitations

- This is a development/test arrangement, not a production trading setup.
- Render Free Key Value is memory-only. A restart or maintenance event can erase queued jobs and task results. Do not use it as a durable order queue.
- The free Render PostgreSQL database expires after its free period. Keep backups of any data you need.
- Keep live trading disabled. Do not start `app.commands.trading_worker` on this PC.
- The worker uses Celery's `solo` pool on Windows-compatible Docker runtime to keep execution single-process and predictable.
- Both containers stop when the PC shuts down. Docker Desktop must be running for them to restart automatically.

## 1. Install Docker Desktop

Install Docker Desktop for Windows from https://www.docker.com/products/docker-desktop/ and enable the WSL 2 backend if prompted. Restart Windows if the installer requests it. Open Docker Desktop and wait until it reports that the engine is running.

## 2. Get the connection URLs privately

In Render, open the `quantdinger-jobs` Key Value service and use **Connect** to copy its **external** connection URL. If external access is disabled, add only your current public IP address as a `/32` entry under Networking / IP allow list. Do not use `0.0.0.0/0`.

In Render, open the PostgreSQL database and copy its **External Database URL**. Keep both URLs private.

## 3. Create the local environment file

In the repository root (same folder as this compose file), create a file named `.env.worker.local`. Do not commit it or send its contents in chat.

Use these entries, replacing the placeholders with the real connection URLs:

```dotenv
DATABASE_URL=postgresql://USER:PASSWORD@EXTERNAL_POSTGRES_HOST:PORT/DATABASE?sslmode=require
CELERY_BROKER_URL=rediss://default:PASSWORD@EXTERNAL_KEY_VALUE_HOST:PORT/0
CELERY_RESULT_BACKEND=rediss://default:PASSWORD@EXTERNAL_KEY_VALUE_HOST:PORT/1
QD_PROCESS_ROLE=celery
```

Use the exact external URLs from Render. If Render supplies a Key Value URL ending in `/0`, use that for `CELERY_BROKER_URL` and the same host/credentials ending in `/1` for `CELERY_RESULT_BACKEND`. Preserve URL-encoded credentials; do not decode special characters.

## 4. Point the Render API at the same queue

Open the Render service `quantdinger-api` > Environment. Add or update these two variables using the **internal** Key Value connection URL from Render's Connect menu:

- `CELERY_BROKER_URL`: internal URL using database `/0`
- `CELERY_RESULT_BACKEND`: internal URL using database `/1`

Save and let Render deploy. Do not replace the existing `DATABASE_URL` or `QD_PROCESS_ROLE`. The API and local worker must use the same Key Value instance and database numbers.

## 5. Start the worker containers

Open PowerShell in the repository root and run:

```powershell
docker compose -f docker-compose.workers.yml up -d --build
```

The first build can take several minutes. The worker consumes the default `celery` queue plus the `ai`, `maintenance`, and `backtest` queues. Beat dispatches the periodic tasks.

## 6. Check status and logs

```powershell
docker compose -f docker-compose.workers.yml ps
docker compose -f docker-compose.workers.yml logs --tail=100 celery-worker
docker compose -f docker-compose.workers.yml logs --tail=100 celery-beat
```

Then open:

- `https://quantdinger-api-veju.onrender.com/api/health/workers`
- `https://quantdinger-api-veju.onrender.com/api/health/ready`

The worker endpoint should eventually show a Celery heartbeat. If it stays empty, inspect the container logs and verify that the external PostgreSQL URL and external Key Value URL are reachable.

## Stop or restart

```powershell
docker compose -f docker-compose.workers.yml down
docker compose -f docker-compose.workers.yml restart
```

Do not use `docker compose down -v`; there are no local data volumes required by this setup.
