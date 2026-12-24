# pos_control_center

Central control plane for **alpha_pos** installs. Hosted by the vendor;
each restaurant's POS phones home here to confirm its license is still
valid.

> **New here? Read [`OPERATIONS_GUIDE.md`](OPERATIONS_GUIDE.md)** — it covers
> both projects end to end: vendor keypair, deployment, onboarding, the
> suspend/resume controls, and the perpetual-unlock escape hatch.

## What lives here

- **`tenants/`** — `Tenant` (one row per signed restaurant) and
  `InviteCode` (one-shot tickets staff issue from the Django admin).
- **`licenses/`** — `LicenseKey` (sha256-stored bearer tokens). The
  cleartext is returned exactly once at registration; lose it and the
  vendor must revoke + reissue.
- **`/api/v1/register`** — exchanges an invite code for a fresh license
  key (the alpha_pos setup wizard calls this).
- **`/api/v1/heartbeat`** — bearer-authenticated phone-home; returns the
  current status, expiry, and any banner message.
- **`/api/admin/`** — bearer-authenticated vendor API for portfolio triage,
  tenant/license control, invites, plans, subscriptions, billing review,
  activity, and service metadata. See [`FRONTEND.md`](FRONTEND.md) for routes.
- **Control center v2** ([`docs/API_V2.md`](docs/API_V2.md)) — everything the
  owner needs to sell and run Alpha POS without a programmer:
  - **Restaurants 360°** (`vendor_api/restaurants.py`, `tenants/portfolio.py`):
    portfolio with state chips, the one-page view of a restaurant, contacts,
    notes, banners, «check now», and the **fleet board**.
  - **Install codes** (`installs/`): `XXXX-XXXX-XXXX` + QR; the engine calls
    `POST /api/v1/install/redeem` and gets licence, cloud sync, region and the
    brand pack in one step.
  - **Brand Studio** (`brands/`): brand packs with versions;
    `brands/packer.py` (library + CLI) validates packs, makes the 1-bit receipt
    logo and the `.ico`, exports `.alphabrand`, and builds branded installers.
  - **Servers and cloud stacks** (`servers/`): a small agent on each server
    (no SSH keys here) provisions, upgrades, backs up and checks cloud stacks;
    see [`servers/README.md`](servers/README.md).
  - **Releases** (`releases/`): till/engine versions, update channels (the
    till's manifest), downloads and share links.
  - **Licence lock fix**: the heartbeat's `expires_at` is now
    `paid_through + grace` and paying restaurants renew
    `BILLING_RENEW_AHEAD_DAYS` early.
- **`/admin/`** — Django admin remains available for direct staff operations.
- **`generate_vendor_keypair`** / **`generate_unlock`** — management
  commands for the Ed25519 perpetual-unlock escape hatch.

## Running locally

```bash
pip install -r requirements-dev.txt
export DEBUG=True SECRET_KEY=dev-key
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 9000
```

Then open `http://127.0.0.1:9000/admin/`, create an `InviteCode`, and
hand its `code` value to an alpha_pos install for the setup wizard.

Try the control center with a realistic fleet on a local database:

```bash
DEBUG=True python manage.py seed_demo   # restaurants 4/5/6/8, a server, a stack, a brand pack
```

## Running tests

```bash
uv venv --python 3.13 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
DEBUG=True .venv/bin/pytest -q
```
## Why a separate repo / project

alpha_pos ships to every restaurant; this control center is yours
alone. Keeping them apart means customers' deployments don't carry
your admin code, and you can iterate on the dashboard without
forcing them to upgrade their POS.
