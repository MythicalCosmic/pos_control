# Control center v2 — API

The v2 surface of `pos_control` (contract: `.sell-ready/CONTROL_CENTER_V2.md`). Same conventions as v1 vendor routes
(`FRONTEND.md`):

- Vendor routes live under `/api/admin/`, need `Authorization: Bearer <vendor access token>`, answer
  `{ "success": true, "data": … }` or the paginated `{ "success": true, "count", "next", "previous", "results" }`;
  errors are `{ "success": false, "code", "message", "errors"? }`.
- Every vendor mutation accepts `Idempotency-Key` (a repeat replays the first answer).
- Ids are integers, money is a decimal string (`"750000.00"`), times are ISO 8601 UTC with `Z`.
- Permissions (superusers have all): the v1 ones plus `installs.manage`, `brands.manage`, `servers.manage`,
  `releases.manage`, `secrets.reveal`. Reads need only a staff login.

---

## 1. Restaurants (tenant 360°)

### `GET /api/admin/restaurants?q=&chip=&sort=`
Portfolio list. `q` searches name, email, slug, city. `chip` keeps rows that carry that chip. `sort` = `name`
(default) | `renewal` | `attention`. Paginated (`page_size` up to 200).

Row (`RestaurantRow`):
```json
{
  "id": 8, "org_name": "Sultan Tandir", "email": "sultantandir@alpha.local",
  "slug": "sultan-tandir", "city": "Istanbul", "country": "TR",
  "status": "ACTIVE",
  "chips": ["OK"],
  "plan": { "id": 3, "code": "enterprise", "name": "Enterprise", "price": "750000.00", "period_days": 30 },
  "balance": "0.00",
  "next_renewal": { "at": "2027-12-18T12:53:00Z", "amount": "750000.00", "covered": false,
                    "renews_from": "2027-12-15T12:53:00Z", "locks_at": "2027-12-21T12:53:00Z", "days_left": 358 },
  "tills": { "total": 1, "online": 1, "quiet": 0, "revoked": 0 },
  "last_seen_at": "2026-12-25T09:12:00Z",
  "cloud": { "id": 2, "health_status": "ok", "api_domain": "sultan-pos.169.58.114.63.nip.io" },
  "brand": { "pack_id": "sultan-tandir", "published_version": 3, "primary": "#8B1E2D" }
}
```
- `status`: `ACTIVE | SUSPENDED | REVOKED | EXPIRED` (same as `tenants`' `computed_status`).
- `chips` (one or more; `OK` only when no other applies):
  `TILLS_OFFLINE` (a non-revoked till silent > `FLEET_QUIET_HOURS`, default 24, or never seen),
  `LICENCE_EXPIRING` (locks within `FLEET_EXPIRING_DAYS`, default 7, and the wallet does not cover the next charge),
  `EXPIRED`, `SUSPENDED`, `CLOUD_DOWN` (a cloud stack whose last check failed or is older than 30 min while ready),
  `BALANCE_LOW` (wallet < next charge on a paid plan and that charge is within `FLEET_BALANCE_LOW_DAYS`,
  default 30), `OK`.
- `next_renewal` is `null` for a free plan or no subscription. `renews_from` = `at − BILLING_RENEW_AHEAD_DAYS`
  (the first moment a heartbeat or the daily job may charge), `locks_at` = when an unpaid till locks
  (`paid_through + grace_days`), `covered` = wallet ≥ amount.
- `cloud`, `brand`, `plan` may be `null`.

### `POST /api/admin/restaurants` (perm `tenants.write`)
Creates a restaurant in one step (the setup wizard). Body:
```json
{ "org_name": "Sultan Tandir", "email": "sultantandir@alpha.local", "slug": "sultan-tandir",
  "city": "Istanbul", "country": "TR", "time_zone": "Europe/Istanbul", "phone": "+90 532 000 00 00",
  "address": "", "notes": "", "plan_id": 3 }
```
`slug` optional (made from the name), `plan_id` optional (binds a subscription; no charge happens).
→ `201 { data: Restaurant360 }`. Errors: `409 tenant_conflict` (email), `409 slug_conflict`, `422 validation_error`.

### `GET /api/admin/restaurants/{id}` → `Restaurant360`
```json
{
  "restaurant": { …RestaurantRow…, "notes": "free text", "created_at": "…",
                  "profile": { "slug": "sultan-tandir", "city": "Istanbul", "country": "TR",
                               "time_zone": "Europe/Istanbul", "phone": "", "address": "",
                               "update_channel": "" } },
  "subscription": { …v1 subscription_data…, "locks_at": "…", "renews_from": "…", "covered": false } | null,
  "pending_plan_change": { …v1 plan_change_data… } | null,
  "tills": [ Till ],
  "cloud_stacks": [ CloudStack ],
  "brand": BrandPackSummary | null,
  "install_codes": [ InstallCode ],
  "downloads": [ Download ],
  "contacts": [ Contact ],
  "notes": [ Note ],
  "activity": [ …v1 control_event_data… ],      // newest 25
  "payments": [ …v1 payment_data… ],            // newest 10
  "setup": { "steps": [ { "key": "restaurant", "done": true }, { "key": "plan", "done": true },
                        { "key": "brand", "done": false }, { "key": "cloud", "done": false },
                        { "key": "install_code", "done": false }, { "key": "installer", "done": false },
                        { "key": "first_till", "done": false } ] }
}
```
`Till` = v1 `license_data` plus:
```json
{ "label": "KASSA-1", "role": "main",
  "licence_state": "ACTIVE",                 // computed: ACTIVE|SUSPENDED|REVOKED|EXPIRED
  "banner": "Maintenance Friday",            // = message
  "last_heartbeat": { …v1…, "orders_24h": 112, "till_version": "1.0.27", "engine_version": "1.0.51",
                      "hostname": "KASSA-1" },
  "check_now": { "requested_at": "…", "delivered_at": null } | null,
  "hours_quiet": 0.1 }
```

### `PATCH /api/admin/restaurants/{id}` (perm `tenants.write`)
Any of `org_name, email, notes, slug, city, country, time_zone, phone, address, update_channel`. → `Restaurant360`.

### `POST /api/admin/restaurants/{id}/subscription` (perm `subscriptions.write`)
`{ "plan_id": 3 }` → creates the subscription if missing and binds the plan (no charge). → `Restaurant360`.

### Contacts and notes (perm `tenants.write` for writes)
- `GET|POST /api/admin/restaurants/{id}/contacts` — `Contact`:
  `{ "id", "name", "role": "owner|manager|accountant|technician|other", "phone", "email", "telegram", "notes",
     "is_primary", "created_at", "updated_at" }` (POST body = the fields without ids/times; `name` required).
- `PATCH|DELETE /api/admin/restaurants/{id}/contacts/{contact_id}`.
- `GET|POST /api/admin/restaurants/{id}/notes` — `Note`: `{ "id", "body", "pinned", "author": {id,name,username}|null,
  "created_at" }` (POST `{ "body", "pinned"? }`); `PATCH|DELETE …/notes/{note_id}` (`pinned`, `body`).

### Messages
- `POST /api/admin/restaurants/{id}/message` `{ "message": "…" }` (perm `licenses.control`) → banner on every
  non-revoked till of the restaurant; `DELETE` clears them. → `{ "affected_license_count", "control_event_ids" }`.
- `POST /api/admin/licenses/{id}/check-now` and `POST /api/admin/restaurants/{id}/check-now` (perm
  `licenses.control`) → the next heartbeat answer carries `"check_now": true` once (the till re-checks licence and
  updates). → `{ "affected_license_count", "requested_at" }`.

### `GET /api/admin/fleet?quiet_hours=24&expiring_days=7`
```json
{
  "generated_at": "…",
  "thresholds": { "quiet_hours": 24, "expiring_days": 7, "backup_max_age_hours": 36, "slow_ms": 1500,
                  "renew_ahead_days": 3 },
  "counts": { "tills_total": 9, "tills_online": 6, "tills_quiet": 2, "licences_expiring": 1, "stacks_total": 3,
              "stacks_down": 0, "stacks_slow": 1, "backups_old": 1 },
  "quiet_tills": [ { "till": Till, "tenant": {id, org_name, email}, "hours_quiet": 30.5 } ],
  "versions": [ { "version": "1.0.50", "count": 5, "tenants": [ {id, org_name, email} ] } ],
  "till_versions": [ { "version": "1.0.26", "count": 1, "tenants": [ … ] } ],
  "expiring": [ { "tenant": {…}, "plan": "Enterprise", "paid_through": "…", "locks_at": "…", "days_left": 2,
                  "balance": "0.00", "amount": "750000.00", "covered": false } ],
  "stacks": [ CloudStack ],
  "backups_old": [ CloudStack ]
}
```

---

## 2. Licence lock fix (heartbeat)

`POST /api/v1/heartbeat` keeps every v1 field. Changes:
- `expires_at` = the moment the till may lock offline = `paid_through + grace_days` for a paid, active
  subscription (`paid_through` for a canceled one, `null` for free / no subscription).
- New fields: `paid_through` (the real paid-through moment), `grace_until` (= `expires_at` or `null`),
  `renews_from`, `check_now` (bool, true once after a vendor «check now»).
- Early renewal: a heartbeat (or `bill_subscriptions`) charges the next period from `BILLING_RENEW_AHEAD_DAYS`
  (default 3) days before `paid_through` when the wallet covers the price. The new period starts at the old
  `paid_through` (no days lost); a lapsed subscription still restarts at the charge moment.

---

## 3. Install codes

### `InstallCode`
```json
{ "id": 5, "tenant": { "id": 8, "org_name": "Sultan Tandir", "email": "…" },
  "role": "main", "state": "ACTIVE",               // ACTIVE | USED | EXPIRED | REVOKED
  "code_hint": "…9TPA", "max_uses": 1, "use_count": 0, "expires_at": "…",
  "plan": { "id": 3, "name": "Enterprise" } | null,
  "cloud": { "sync_url": "https://sultan-pos…/api/sync", "branch_id": "sultan-tandir-main",
             "has_branch_token": true, "stack_id": 2 } | null,
  "region": { "country": "TR", "time_zone": "Europe/Istanbul", "language": "tr", "currency": "TRY" },
  "brand_version": { "pack_id": "sultan-tandir", "version": 3 } | null,
  "label": "Front till", "created_by": {id,name,username}|null, "created_at": "…",
  "revoked_at": null,
  "redemptions": [ { "id", "role", "hostname", "fingerprint", "engine_version", "till_version", "ip",
                     "license": { "id": 14, "key_prefix": "pV7K4wQx" } | null, "created_at" } ] }
```

- `GET /api/admin/install-codes?tenant=&state=` (paginated).
- `POST /api/admin/install-codes` (perm `installs.manage`):
  ```json
  { "tenant_id": 8, "role": "main", "max_uses": 1, "expires_in_hours": 72, "plan_id": 3,
    "cloud": { "stack_id": 2 }  |  { "sync_url": "…", "branch_id": "…", "branch_token": "…" } | null,
    "region": { "country": "TR", "time_zone": "Europe/Istanbul", "language": "tr", "currency": "TRY" } | null,
    "brand_version": 3 | null, "label": "" }
  ```
  `region` defaults from the published brand pack, else the restaurant profile, else Uzbekistan. `brand_version`
  defaults to the published version (`false` = no brand pack: the till keeps its built-in kit). A `terminal` code
  ignores `plan_id` and `cloud`.
  → `201 { data: { …InstallCode…, "code": "K7QD-2MHX-9TPA", "qr_svg": "data:image/svg+xml;base64,…" } }`
  (the cleartext code is in this answer and in `reveal` only).
- `GET /api/admin/install-codes/{id}` → `InstallCode`.
- `POST /api/admin/install-codes/{id}/reveal` (perm `installs.manage`, audited) → `{ "code", "qr_svg" }`.
- `POST /api/admin/install-codes/{id}/revoke` (perm `installs.manage`) `{ "reason"? }` → `InstallCode`.

### `POST /api/v1/install/redeem` (public; the engine calls it)
Request and answers exactly as in the contract (§3); `data` also carries `server_now` (the engine may anchor its
clock on it) and `license.expires_at` (the offline lock moment, like the heartbeat's). Codes are matched case-insensitively with dashes/spaces
ignored. Errors: `404 INSTALL_CODE_UNKNOWN`, `410 INSTALL_CODE_USED`, `410 INSTALL_CODE_EXPIRED` (also a revoked
code), `409 INSTALL_CODE_ROLE` (a terminal code redeemed as main or the reverse), `422 validation_error`,
`429 RATE_LIMITED` (+ `Retry-After`; `INSTALL_REDEEM_MAX_FAILURES` failures per IP per
`INSTALL_REDEEM_WINDOW_SECONDS`, defaults 10 / 900 s). Error bodies: `{ "success": false, "code", "message" }`.

### `GET /api/v1/install/brand/<token>.alphabrand` (public)
The brand pack of the redeemed code (zip, `application/zip`), `X-Content-SHA256` header. The token is bound to one
redemption, valid 1 h, at most 3 downloads (a retry after a broken transfer). `404` unknown, `410` used up/expired.

---

## 4. Brand Studio

`BrandPackSummary`:
```json
{ "id": 3, "pack_id": "sultan-tandir", "name": "Sultan Tandir",
  "tenant": { "id": 8, "org_name": "Sultan Tandir", "email": "…" } | null,
  "published_version": 3, "latest_version": 4, "primary": "#8B1E2D",
  "updated_at": "…", "created_at": "…" }
```
`BrandVersion`:
```json
{ "id": 11, "pack_id": "sultan-tandir", "version": 3, "published": true,
  "brand": { …brand.json, normalized with defaults… },
  "assets": [ { "name": "mark.png", "size": 48211, "sha256": "…", "width": 1024, "height": 1024,
                "generated": false, "url": "/api/admin/brands/sultan-tandir/versions/3/assets/mark.png" } ],
  "validation": { "ok": true, "errors": [], "warnings": [ "wordmark.png missing: the till uses the mark + name" ] },
  "archive": { "size": 93112, "sha256": "…" } | null,
  "notes": "", "created_by": {…}|null, "created_at": "…" }
```
- `GET /api/admin/brands` (paginated summaries; `?tenant=`).
- `POST /api/admin/brands` (perm `brands.manage`) `{ "tenant_id": 8, "pack_id"?: "sultan-tandir", "name"?: "…" }`
  → `201 BrandPackSummary` (no version yet). `409 pack_conflict`.
- `GET /api/admin/brands/{pack_id}` → `{ …BrandPackSummary…, "versions": [ BrandVersion (without brand) ] }`.
- `GET /api/admin/brands/{pack_id}/versions/{version}` → `BrandVersion`.
- `POST /api/admin/brands/{pack_id}/versions` (perm `brands.manage`, `multipart/form-data`): field `brand` (the
  brand.json as a JSON string; `id` and `version` are set by the server), optional files `mark`, `wordmark`,
  `wordmark_dark`, `receipt`, `app_ico`, `splash`, optional `remove` (comma list of asset names), `notes`, and
  `from_version` (copy the assets you did not send from that version; default the latest). Missing `receipt.png`
  and `app.ico` are generated from the mark. → `201 BrandVersion`; an invalid pack → `422 brand_invalid` with
  `errors: { "validation": [ "…" ] }`.
- `POST /api/admin/brands/{pack_id}/publish` (perm `brands.manage`) `{ "version": 3 }` → `BrandPackSummary`.
- `GET /api/admin/brands/{pack_id}/versions/{version}/assets/{name}` → the file (image/png, image/x-icon).
- `GET /api/admin/brands/{pack_id}/versions/{version}/archive` → `.alphabrand` (zip).
- `POST /api/admin/brands/analyze-logo` (`multipart`, field `file`, max 8 MiB) →
  ```json
  { "width": 1024, "height": 1024, "has_alpha": true, "square": true,
    "dominant": [ { "hex": "#2A1A10", "share": 0.41 } ],
    "suggestions": [ { "primary": "#8B1E2D", "on_primary": "#FFFFFF", "accent": "#D4A24C", "paper": "#FBF7F2",
                       "contrast_on_primary": 8.9, "label": "From the logo" } ],
    "warnings": [ "The logo is not square: it will be centred on a transparent square." ] }
  ```
- `GET /api/admin/brands/presets` → `{ "regions": { "UZ": { …region… , "payments": {…} }, "TR": {…} } }`.
- `POST /api/admin/brands/{pack_id}/versions/{version}/installer` (perm `brands.manage`):
  `{ "release_id": 4, "engine_release_id": 7 | null, "install_code_id": 5 | null, "role": "main" | "terminal" | null,
     "server_url": "" }` → `201 Download` (the built file: universal setup + overlay; listed under the restaurant).
  `409 release_missing_file` when the release has no setup file on this server.
- `POST /api/admin/brands/{pack_id}/versions/{version}/snapshots` → `{ "available": false, "reason": "…" }` or
  `{ "available": true, "images": [ { "name": "login.png", "url": "…" } ] }` (runs the Linux till with
  `--snapshot` when `TILL_SNAPSHOT_BINARY` is set).

### Downloads
`Download`:
```json
{ "id": 9, "tenant": {…}|null, "kind": "branded_installer", "label": "Sultan Tandir POS 1.0.27 (main till)",
  "filename": "SultanTandir-POS-Setup-1.0.27-main.exe", "size": 104857600, "sha256": "…",
  "release": { "id": 4, "product": "till", "version": "1.0.27" } | null,
  "brand_version": { "pack_id": "sultan-tandir", "version": 3 } | null,
  "created_by": {…}|null, "created_at": "…" }
```
- `GET /api/admin/downloads?tenant=` (paginated). `GET /api/admin/downloads/{id}/file` → the file.
- `POST /api/admin/downloads/{id}/share` `{ "hours": 72 }` → `{ "url": "https://control…/api/v1/downloads/<signed>",
  "expires_at": "…" }` — a link that works without login until it expires.

---

## 5. Servers, cloud stacks, agent

`Server`:
```json
{ "id": 1, "name": "Smart Food VPS", "provider": "contabo", "host": "169.58.114.63", "notes": "",
  "agent": { "state": "online", "enrolled_at": "…", "last_seen_at": "…", "version": "1.0",
             "facts": { "hostname": "vmi…", "os": "Ubuntu 24.04", "docker": "27.3.1", "cpus": 8,
                        "mem_mb": 24000, "disk_free_gb": 120.4, "load": [0.4, 0.3, 0.2] } },
  "settings": { "caddy_file": "/root/alpha_pos_server/caddy/Caddyfile", "caddy_container": "caddy",
                "stacks_root": "/root", "edge_network": "edge" },
  "stacks": 2, "created_at": "…" }
```
`agent.state`: `not_enrolled | online (seen < 2 min) | late (< 15 min) | offline`.

- `GET|POST /api/admin/servers` (POST perm `servers.manage`: `name, provider, host, notes, settings?`).
- `GET|PATCH /api/admin/servers/{id}`.
- `POST /api/admin/servers/{id}/enroll` (perm `servers.manage`) → `{ "command": "curl -fsSL https://control…/api/agent/install.sh | sudo bash -s -- <token>",
  "token_expires_at": "…" }`. The token is single use (24 h). Re-running replaces the agent's credentials.

`CloudStack`:
```json
{ "id": 2, "tenant": {…}, "server": { "id": 1, "name": "Smart Food VPS", "host": "169.58.114.63" },
  "slug": "sultan", "status": "ready",          // draft | provisioning | ready | failed | upgrading | stopped
  "compose_project": "sultan_tandir_cloud", "stack_dir": "/root/sultan-tandir-pos",
  "api_domain": "sultan-pos.169.58.114.63.nip.io", "panel_domain": "sultan-panel.169.58.114.63.nip.io",
  "api_url": "https://sultan-pos…", "panel_url": "https://sultan-panel…", "sync_url": "https://sultan-pos…/api/sync",
  "branch_id": "sultan-tandir-main", "has_branch_token": true, "admin_email": "admin@sultantandir.local",
  "server_image": "alpha_pos_server:sultan-tz-6c112ba", "panel_image": "alpha-pos-panel:16d736f",
  "time_zone": "Europe/Istanbul",
  "health": { "status": "ok", "checked_at": "…", "response_ms": 212, "version": "ok 6c112ba-sultan",
              "detail": "" },                    // status ok | slow | down | unknown
  "last_backup_at": "…", "backup_every_hours": 24, "last_job": AgentJob(short) | null,
  "created_at": "…", "updated_at": "…" }
```
- `GET /api/admin/stacks?tenant=&server=`.
- `POST /api/admin/stacks` (perm `servers.manage`) — create + queue `provision_stack`:
  `{ "tenant_id": 8, "server_id": 1, "slug": "sultan", "api_domain"?: "…", "panel_domain"?: "…",
     "server_image": "alpha_pos_server:663a277", "image_source": "local" | "pull",
     "panel_image": "" , "time_zone": "Europe/Istanbul", "admin_email": "admin@sultantandir.local",
     "org_name"?: "Sultan Tandir", "branch_id"?: "sultan-main" }` → `201 { "stack": CloudStack, "job": AgentJob }`.
  Domains default to `<slug>-pos.<host>.nip.io` / `<slug>-panel.<host>.nip.io`.
  **Adopt** a stack that already runs (set up by hand): add `"adopt": true, "stack_dir", "compose_project",
  "branch_token"?, "admin_password"?` → `201 { "stack": CloudStack (status ready), "job": null }` — no job runs.
- `GET /api/admin/stacks/{id}`; `PATCH` (`backup_every_hours`, `notes`, images).
- `POST /api/admin/stacks/{id}/jobs` (perm `servers.manage`) `{ "kind": "upgrade_stack" | "backup_stack" |
  "health" | "restart_stack", "params": { "server_image"?: "…" } }` → `201 AgentJob`.
- `POST /api/admin/stacks/{id}/reveal` (perm `secrets.reveal`, audited) → `{ "admin_email", "admin_password",
  "branch_token" }`.

`AgentJob`:
```json
{ "id": 31, "kind": "provision_stack", "status": "running",   // queued | running | succeeded | failed | cancelled
  "server": { "id": 1, "name": "…" }, "stack": { "id": 2, "slug": "sultan" } | null,
  "params": { … no secrets … }, "result": { … } | null, "error": "",
  "created_by": {…}|null, "created_at": "…", "claimed_at": "…", "finished_at": null,
  "log_count": 42 }
```
- `GET /api/admin/jobs?server=&stack=&status=` (paginated).
- `GET /api/admin/jobs/{id}?after=<seq>` → `{ "job": AgentJob, "lines": [ { "seq": 43, "ts": "…",
  "stream": "out|err|step", "text": "…" } ], "next_after": 57 }` (poll every 1–2 s while running).
- `POST /api/admin/jobs/{id}/cancel` (perm `servers.manage`) → `AgentJob` (a queued job is cancelled at once; a
  running one is asked to stop at its next step).

Agent protocol (`/api/agent/`, not for the UI): `GET install.sh`, `GET agent.py`, `POST enroll`, `POST poll`,
`POST jobs/{id}/log`, `POST jobs/{id}/finish` — see `servers/README.md`.

---

## 6. Releases

- `GET /api/admin/releases` →
  ```json
  { "products": {
      "till":   { "releases": [ Release ], "channels": [ Channel ] },
      "engine": { "releases": [ Release ], "channels": [ Channel ] } },
    "installed": [ { "tenant": {…}, "channel": "sultan", "till_versions": ["1.0.26"],
                     "engine_versions": ["1.0.50"], "tills": 1 } ],
    "sources": { "update_repo": { "scanned_at": "…", "versions": ["1.0.50", "1.0.49"] } | null,
                 "downloads_manifest": { "imported_at": "…", "groups": [ { "id": "sultan", "name": "Sultan Tandir",
                    "till": "1.0.26", "server": "1.0.50" } ] } | null } }
  ```
  `Release`: `{ "id", "product": "till|engine", "version", "notes", "source": "upload|server_file|update_repo|manifest",
  "artifact": { "filename", "size", "sha256" } | null, "channels": ["stable"], "created_at" }`.
  `Channel`: `{ "id", "product", "name", "description", "release": { "id", "version" } | null,
  "manifest_url": "https://control…/api/v1/updates/till/stable/manifest.json", "tenants": [ {…} ], "updated_at" }`.
- `POST /api/admin/releases` (perm `releases.manage`, `multipart`: `product, version, notes, file`) or JSON
  `{ "product", "version", "notes", "server_path" }` (a file already on the control server under
  `RELEASES_IMPORT_DIR`) → `201 Release`.
- `POST /api/admin/channels` (perm `releases.manage`) `{ "product": "till", "name": "stable", "description" }` →
  `201 Channel`; `PATCH /api/admin/channels/{id}` (`description`).
- `POST /api/admin/channels/{id}/promote` (perm `releases.manage`) `{ "release_id": 4 }` → `Channel` (audited; tills
  whose update address is this channel's manifest see the version at their next check).
- `POST /api/admin/releases/import-manifest` (perm `releases.manage`) — body = the downloads portal
  `manifest.json` → `{ "groups": [ … ] }` (local file paths are dropped).
- `POST /api/admin/releases/scan-update-repo` (perm `releases.manage`) → `{ "versions": [ … ] }` (reads
  `UPDATE_REPO_DIR/metadata/targets.json`).
- Public: `GET /api/v1/updates/<product>/<channel>/manifest.json` → `{ "version", "url", "sha256", "notes" }` (the
  till's update manifest format) and `GET /api/v1/updates/<product>/<channel>/<release_id>/<filename>` → the file.
- `PATCH /api/admin/restaurants/{id}` `{ "update_channel": "stable" }` assigns a restaurant to a channel.

## System status
`GET /api/admin/system/status` gains `v2`: `{ "public_url", "secrets_key": "dedicated|derived_from_secret_key",
"files_root_writable", "update_repo", "releases_import_dir", "snapshot_binary", "renew_ahead_days" }` — what is
configured on this server (the Settings page can list what is missing).

## Event actions added
`INSTALL_CODE_CREATE, INSTALL_CODE_REVOKE, INSTALL_CODE_REDEEM, INSTALL_CODE_REVEAL, CHECK_NOW, TENANT_UPDATE,
CONTACT_CHANGE, NOTE_CHANGE, BRAND_VERSION_CREATE, BRAND_PUBLISH, INSTALLER_BUILD, DOWNLOAD_SHARE, SERVER_CREATE,
SERVER_UPDATE, AGENT_ENROLL_TOKEN, AGENT_ENROLLED, STACK_CREATE, STACK_UPDATE, STACK_REVEAL, JOB_QUEUE, JOB_FINISH,
JOB_CANCEL, RELEASE_CREATE, CHANNEL_CREATE, CHANNEL_PROMOTE, MANIFEST_IMPORT, SUBSCRIPTION_BIND`.
