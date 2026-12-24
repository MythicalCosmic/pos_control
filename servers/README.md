# Servers, cloud stacks and the server agent

The control center sets up and looks after each restaurant's cloud server
without keeping any SSH key or password. Every managed server runs one small
agent that asks the control center for work over HTTPS.

## Adding a server (what the owner does)

1. Control center → Servers → **Add server** (name, provider, public IP).
2. **Install the agent**: the page shows one command, valid for 24 hours and
   usable once:

   ```bash
   curl -fsSL https://control.<ip>.nip.io/api/agent/install.sh | sudo bash -s -- <token>
   ```

3. Log in to the server as root, paste it, wait until the server shows
   **Online** (under a minute).
4. Optional, once: in the server's settings give the shared Caddyfile path and
   the Caddy container name, so new stacks get their HTTPS site automatically.

The server needs Python 3 and Docker with the compose plugin. The cloud server
image (`alpha_pos_server:<tag>`) must be on the server (`docker load` once) or
in a registry the server can pull from.

## What the agent can do (and nothing else)

`servers/agent/alpha_pos_agent.py` (standard library only) runs these jobs:

| job | what it does |
|---|---|
| `provision_stack` | stack folder; `docker-compose.yaml` (db, redis, media_init, web; web on the shared `edge` network as `<slug>-web`, no host ports); `.env` with a fresh `SECRET_KEY`, database password and licence Fernet key made on the server, plus the branch token and admin login sent sealed in the job; image (already there, `docker pull`, or download + SHA-256 + `docker load`); database; server (migrations run on start); `activate_offline --perpetual`; `bootstrap_admin`; optional admin panel container; a managed block in the Caddyfile (validated by Caddy before it is written, backup kept) and a reload; health check. |
| `upgrade_stack` | backup, new image, migrations, health check; on failure the previous image is put back and the database restored from the pre-upgrade backup. |
| `backup_stack` | `pg_dump -Fc` into `<stack>/backups/`, keeps the last 14. |
| `health` | containers, `/healthz` inside and outside, disk, last backup. |
| `restart_stack` | restart the server container, wait for `/healthz`. |

Every parameter is checked by the control center and again by the agent
(names, domains, image references, paths inside the stacks root). Commands
run as argument lists, never through a shell, under a watchdog timeout.
Secrets are redacted from the logs.

## Protocol (`/api/agent/`)

| call | auth | body → answer |
|---|---|---|
| `GET install.sh` | none | the installer, with this service's URL and the agent's SHA-256 |
| `GET agent.py` | none | the agent (`X-Content-SHA256`) |
| `POST enroll` | one-time token in the body | `{enroll_token, facts}` → `{agent_token, server_id, poll_seconds}` |
| `POST poll` | `Bearer <agent token>` | `{facts, agent_version}` → `{job: {id, kind, params, secrets, settings} | null, poll_after_s}` |
| `POST jobs/<id>/log` | agent token | `{lines: [{seq, ts, stream: out|err|step, text}]}` → `{cancel, open}` (duplicate `seq` ignored) |
| `POST jobs/<id>/finish` | agent token | `{status: succeeded|failed|cancelled, exit_code, result, error}` |

Only token hashes are stored. A job's secrets are sealed at rest
(`vendor_api.secretbox`) and wiped when it finishes. An agent only ever sees
its own server's jobs. If the agent restarts in the middle of a job, the job
is marked failed (its outcome is unknown) at the next poll.

## Routine jobs (cron on the control server)

```cron
*/5 * * * *  cd /root/pos_control && docker compose -f docker-compose.yaml -f docker-compose.edge.yml exec -T web python manage.py check_stacks   >/dev/null
15  * * * *  cd /root/pos_control && docker compose -f docker-compose.yaml -f docker-compose.edge.yml exec -T web python manage.py queue_due_jobs >/dev/null
```

`check_stacks` probes `https://<api domain>/healthz` (ok / slow over
`FLEET_SLOW_MS` / down); `queue_due_jobs` queues a backup for every ready stack
whose last backup is older than its `backup_every_hours`.

## The admin panel image

The agent starts the panel as `docker run … -e API_UPSTREAM=<slug>-web:8000
-e PANEL_DEFAULT_LOCALE=… -e PANEL_CURRENCY=… -e PANEL_TIME_ZONE=…
-e PANEL_LOYALTY=… <panel image>`. That needs the panel to read these at run
time (one image for every restaurant); see the control center report for the
exact change in `pos-cloud-admin-table`. Until then leave the panel image empty
and run the panel as today.
