# AGENTS.md

Quick-start for agents working in the Onspot WiFi billing repo. Detailed project
architecture, business rules, and table schemas already live in `AGENT_CONTEXT.md`
— read it first. This file only adds operational gotchas that are easy to miss.

## Layout

- `app.py` — Flask app, all routes, rate limiter, APScheduler jobs (single **2219**-line file; previously 1769).
- `database.py` — Postgres-only schema + queries (`init_db()` runs at import time). **Short-lived SSL connections, NOT pooled** (`init_pool()` is a no-op).
- `daraja.py` — Safaricom M-Pesa Daraja STK push + access token + C2B handling.
- `mikrotik.py` — thin RouterOS API wrapper (`activate_user`, `remove_user`, `get_active_users`).
- `config.py` — env-driven `Config` class. Raises `RuntimeError` at import if `DATABASE_URL` is missing.
- `templates/` — Jinja2 templates. Reseller theme uses CSS vars `--brand`/`--brand-accent` defined in `templates/reseller_base.html`; tokens live in `static/theme.css`.
- `static/style.css` — green Onspot theme tokens (`--accent: #1D9E75`).
- `hotspot/login.html` — generated captive-portal redirect page (see MikroTik scripts below).
- `templates/scripts/poller.rsc`, `poller-stub.rsc`, `router-config.rsc` — RouterOS scripts pushed to routers.
- `render.yaml` — Render deployment (Postgres via external env, disk `/data` for SQLite fallback).

## Run / Test / Deploy

```bash
pip install -r requirements.txt        # flask, requests, gunicorn, psycopg2-binary, apscheduler, routeros-api
python app.py                          # dev server on 0.0.0.0:5000, debug=True
gunicorn app:app                       # production entrypoint (per render.yaml)
python test_db.py                      # hand-rolled integration smoke test (no pytest)
```

`test_db.py` is **not** a unit test suite. It runs `init_db()` then exercises router /
reseller / transaction / payout / scheduler paths against a live database, including a
Paystack **1.5% fee deduction** check (expects `98.50` net on a KES 100 payment). There
is no lint, typecheck, or CI configured.

## Environment

| Var | Required | Notes |
|---|---|---|
| `DATABASE_URL` (or `SUPABASE_DB_URL`) | yes | Must be a Postgres DSN. `config.py` checks `SUPABASE_DB_URL` first, then `DATABASE_URL`; raises on import if neither. `render.yaml` ships `onspot.db` as a default — override in Render env to a real Postgres URL. |
| `SECRET_KEY` | yes (prod) | Flask session signing. `render.yaml` auto-generates. Dev defaults to `'dev-secret'`. |
| `ADMIN_PASSWORD` | yes (prod) | **Plaintext compared** (`app.py:152`), not hashed. Default `'admin123'`. |
| `POLL_SECRET_KEY` | yes | Sent by routers as `X-Poll-Key` header. Default `'poll-secret'`. |
| `PAYSTACK_SECRET_KEY` | soft | Falls back to `'sk_test_placeholder'` if unset — silently disables real Paystack calls in dev. |
| `DARAJA_*` | yes (for M-Pesa) | `DARAJA_CALLBACK_URL` is hardcoded to `https://onspot-3hq4.onrender.com/pay/daraja/callback` — change for self-hosted deploys. |
| `MIKROTIK_*` | only for setup scripts | `MIKROTIK_HOST`/`USER`/`PASSWORD`. Defaults: `192.168.88.1`/`admin`/`content0`. |

## Gotchas (easy to miss)

- **`test_db.py` line 3** hardcodes `sys.path.append(r'c:\Users\Home\Documents\Onspot')`.
  Won't run on macOS/Linux/other machines — edit or `cd` into the repo before invoking.
- **Admin password is plaintext-compared** (`app.py:152`), not hashed. Reseller passwords
  use `werkzeug.security` hashing — don't conflate the two when editing auth.
- **`database.init_db()` runs on import** (`app.py:37-38`). Every gunicorn worker hits the
  DB at boot. Idempotent via `CREATE TABLE IF NOT EXISTS`, but be aware when tracing
  startup latency.
- **Rate limiter is in-memory** (`_rl_store` dict in `app.py:36-48`). It does not
  survive restarts and does not share state across gunicorn workers — a redeploy resets
  the buckets; multi-worker deploys undercount. Document before adding stricter limits.
- **Postgres-only schema**. `database.py` uses `SERIAL`, `ON CONFLICT`, `RETURNING id`.
  The `onspot.db` file in the repo root is leftover from earlier SQLite era — do not
  treat it as the live DB on Render.
- **Connections are short-lived, NOT pooled**. `database.init_pool()` is a no-op;
  `get_db()` opens a fresh `psycopg2.connect(dsn=..., sslmode='require')` per call to
  avoid TLS "bad record mac" reuse errors across worker threads.
- **`router_cleanup_confirmed_at`** (sessions) is referenced by
  `get_recently_expired_sessions`/`mark_session_router_cleaned` but is **NOT created by
  `init_db()`** — it may need a manual `ALTER TABLE sessions ADD COLUMN ...` migration.
- **MikroTik helper scripts (`setup_router.py`, `upload_login.py`, `make_login_file.py`)
  require `routeros_api`**. It is now in `requirements.txt`, but these are still
  dev/ops tools rather than runtime deps.
- **Poller update/rollback are disabled**. `/setup/update-poller.rsc`,
  `/setup/rollback-poller.rsc` return HTTP 410, `/api/routers/<id>/update-poller` returns
  `{'status':'disabled'}`, and `routeros_scripts.py` returns no-op `:log warning` scripts.
- **`hotspot/login.html` is regenerated by `make_login_file.py`**. It embeds the Flask
  server's LAN IP at generation time. If the host IP changes, regenerate before
  re-uploading to the MikroTik.
- **`pay_daraja_callback` URL is hardcoded** in `config.py`. For a non-Render deploy,
  set `DARAJA_CALLBACK_URL` and also register it with Safaricom Daraja.
- **Orphan type-suppressor comments** (`# pyrefly: ignore [missing-import]`) on
  `app.py:2` and `upload_login.py:1` — there is no `pyrefly.toml`/`pyproject.toml`.
  Don't add more suppressors without first adding config.
- **`site_type` on `routers` ('owned' vs 'legacy_licensed')**: All fleet aggregates
  (`get_dashboard_stats()`, `get_active_sessions()`, `get_all_routers()`) MUST filter
  `COALESCE(site_type, 'owned') = 'owned'`. Rodgers Maina (Police Canteen) is the only
  `legacy_licensed` router; his sales/heartbeat must not pollute fleet stats.
- **Legacy licensee payouts**: Rodgers Maina retains 100% of his hotspot sales and
  requests payouts via the reseller portal. Requests are managed at `/admin/resellers`;
  the admin dashboard Legacy License Account card alerts admins when pending requests exist.
- **Scheduler double-start guard** (`app.py:2208-2214`) uses `WERKZEUG_RUN_MAIN`. When
  `app.debug` is False, the scheduler starts on import. If you call `app.run()` from a
  custom entrypoint, double-check `scheduler.running` before calling `.start()` again.

## Conventions

- **No comments in code unless asked.** Existing files may have docstrings (database,
  daraja, mikrotik) — that's the project style for module-level docs only.
- **Templates**: keep dashboard panel structure intact when restyling; recolor by swapping
  CSS vars (`--brand`, `--brand-accent`, `--accent`) rather than rewriting selectors.
  Onspot's primary green is `#1D9E75` (see `static/style.css` and `templates/reseller_base.html`).
- **CSS tokens live in two places**: `static/style.css` (admin/portal, `--accent`) and
  `templates/reseller_base.html` (reseller, `--brand`/`--brand-accent`). Edit both if a
  brand color changes.
- **API auth**: router-facing endpoints (`/api/pending`, `/api/next-session`, etc.) are
  guarded by `@require_poll_key` checking `X-Poll-Key` against `Config.POLL_SECRET_KEY`.
  Web/admin/reseller routes use Flask session via `@require_admin_session` /
  `@reseller_login_required`.
- **MAC validation**: `_valid_mac()` accepts `XX:XX:XX:XX:XX:XX` or `XX-XX-...`. Use it
  for any user-supplied MAC before hitting the DB.

## When adding features

- New database table → add to `database.init_db()` with `CREATE TABLE IF NOT EXISTS`.
- New scheduled job → register after the existing seven jobs in `app.py:2200-2206`
  (expire_sessions, cleanup_old_records, check_router_status, expire_vouchers_job,
  expire_stale_pending_transactions_job, process_subscriptions_job,
  cleanup_abandoned_pending_routers_job).
- New reseller-facing page → extend `templates/reseller_base.html` (`{% block content %}`),
  not `admin.html`.
- New external webhook (Daraja/Paystack) → verify signature, then call a `database.update_*`
  helper; never mutate DB state directly from the route handler.
