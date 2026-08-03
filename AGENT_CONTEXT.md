## Project Overview
This project is a Python Flask hotspot management web application that interacts with PostgreSQL and MikroTik routers. It provides administrative and reseller interfaces for managing users, packages, routers, offline voucher codes, and bypass whitelists.

## Monetization Model (Flat Subscription — Updated Aug 2026)
Onspot charges a **flat KES 500 per router per month** (Starter plan) with an **optional one-time KES 1,000 installation fee** ("done for you" setup). There are **no per-transaction fees, no free trial, and no custom/enterprise tier**. Resellers keep **100% of customer revenue**.

- **Starter** — KES 500/router/month flat. Includes M-Pesa STK Push, branded captive portal, voucher generation & bulk import, bandwidth control, real-time analytics, anti-bypass firewall, multi-tenant agent support, WhatsApp support & system updates.
- **One-Time Installation** — KES 1,000 optional. Covers device configuration, hotspot setup, M-Pesa integration, customer login portal, basic testing & optimisation. Customers can skip and self-install.

### Billing & Recurring Charges
- Recurring monthly charge of KES 500 per active router via **Paystack**.
- `initiate_subscription_charge()` first tries a **Paystack recurring authorization charge** (reusing a saved `authorization_code` stored on the `subscriptions` registry). If no saved auth exists, it falls back to a fresh **STK Push** via Paystack charge.
- Every billing attempt is logged to the `billing_attempts` table (method, amount, status, response code/message).
- **Grace period**: 3 days after `next_billing_date`. After that, the router's `subscription_status` is set to `suspended`, which blocks the MikroTik polling endpoints (`/api/pending-sessions`, `/api/session-updates`, `/api/next-session`).
- `process_subscription_success()` captures the Paystack `authorization_code` + `customer_code` after a successful payment and stores them on the `subscriptions` registry for future recurring charges.

## Key Directories & File Purposes
- `hotspot/`: Hotspot-specific files, primarily `login.html` for client authentication.
- `static/`: Stores static assets like CSS (`style.css`), logos, and favicons.
- `templates/`: Contains Jinja2 HTML templates for staff, reseller, admin, and portal views.
- `app.py`: The main entry point for the Flask application, defining routes, in-memory rate limiting, and background scheduler jobs.
- `database.py`: Handles database connections, tables schema migrations (`init_db()`), offline voucher generation logic, and trusted device queries.
- `mikrotik.py`: Contains logic for interacting with MikroTik routers.
- `migrate_to_subscriptions.py`: One-off migration script to move existing routers/customers from the old per-transaction fee system onto the flat subscription model.

## Common Patterns & Conventions
- **Web Framework**: Flask is used for routing, request handling, and templating.
- **Templating**: Jinja2 for rendering dynamic HTML pages (`.html` files in `templates/`).
- **Authentication**: User sessions (`flask.session`) are used for authenticated access, with password hashing via `werkzeug.security`.
- **Error Handling**: Custom error pages and `flash` messages for user feedback.

## Database Schema (Subscription Model)
- **`subscriptions`** — registry per router: `router_id` (unique), `plan_type` (default 'starter'), `monthly_fee` (default 500), `billing_cycle_start`, `next_billing_date`, `status` (active/past_due/suspended), `installation_fee_paid` (bool), `paystack_auth_code`, `paystack_customer_code`, `paystack_subscription_code`, `grace_period_days` (default 3).
- **`subscription_payments`** — payment history per router: `router_id`, `amount`, `payment_type` ('subscription' or 'installation'), `status`, `paystack_reference`, `paid_at`.
- **`billing_attempts`** — audit log of each charge attempt: `router_id`, `payment_id`, `method` ('paystack_charge' or 'paystack_subscription'), `amount`, `status`, `response_code`, `response_message`.
- **`routers`** — carries subscription columns (`plan_type`, `monthly_fee`, `billing_cycle_start`, `next_billing_date`, `subscription_status`, `installation_fee_paid`) that are mirrored into `subscriptions` via `sync_subscription_registry()`.

## New Features & Database Schema (Added July 2026)
- **Voucher System**: Allows resellers to generate prepaid access code batches (8-character codes like `XXXX-XXXX` using a Base32-style alphabet). 
  - *Business Rules*: Generation cost is deducted from reseller balance instantly at **full plan price** (reseller keeps 100% of revenue). Reseller voucher outstanding limit is a flat quota (default 50, no tier-based quotas). Vouchers expire in 7 to 180 days (default 30).
  - *Tables*: `voucher_batches` and `vouchers` (indexed on batch and status).
  - *Redemption*: accepts `code` and `mac` via `/portal/redeem`. Handled using `SELECT ... FOR UPDATE` row-level locks and protected by an in-memory sliding window rate limiter (max 5 attempts per minute per IP/MAC).
- **Trusted Device Whitelist**: Allows bypassing payment screens entirely on specific client devices.
  - *Business Rules*: Platform admin devices bypass payment globally on all routers. Reseller devices bypass payment only on routers owned by that reseller. Checked before captive portal UI initialization.
  - *Tables*: `trusted_devices` (unique index on MAC, owner type, and reseller ID scope).
- **Database Connection Pooling**: `database.py` uses `psycopg2.pool.ThreadedConnectionPool` (1-20 connections) wrapped in `PooledConnection` to manage connections efficiently across worker threads without incurring per-query connection setup latency.
- **Reseller Theme & UI System**: Templates (`reseller_base.html`, `reseller_dashboard.html`) adhere strictly to theme CSS custom variables (`var(--card)`, `var(--surface)`, `var(--text)`, `var(--border)`, `var(--primary)`), ensuring accessible contrast ratios in both light and dark modes.

## Dependencies & Config
- **Key Dependencies**: `flask`, `requests`, `gunicorn`, `psycopg2-binary` (PostgreSQL driver), `apscheduler`.
- **Configuration**: 
  - `config.py`: Defines application-wide settings, loaded from environment variables (e.g., `DATABASE_URL`, `PAYSTACK_SECRET_KEY`, `POLL_SECRET_KEY`).
  - `render.yaml`: Deployment configuration for the Render platform, mounting persistent data and configuring PostgreSQL variables.
  - `requirements.txt`: Lists all Python dependencies.

## Workflow Examples
- **Voucher Redemption**: User enters voucher code at `/portal` -> `/portal/redeem` validates code and status -> creates a transaction-less session with status `pending` -> MikroTik router polls `/api/pending-sessions` -> grants internet access.
- **Trusted Device Connection**: User connects through router -> `/portal` check runs first -> matches MAC address in `trusted_devices` table -> automatically grants direct bypass session -> client skips payment UI.
- **Voucher Generation**: Reseller logs in -> navigates to Vouchers -> selects plan and quantity -> system locks reseller balance, checks flat quota, generates cryptographically random codes, and decrements wallet balance at full plan price.
- **Subscription Billing**: Scheduler runs `process_subscriptions_job()` every 12h -> finds routers past `next_billing_date` -> `initiate_subscription_charge()` attempts Paystack recurring charge (saved auth) or STK Push -> logs to `billing_attempts` -> after 3-day grace period, suspends router (blocks MikroTik polling).