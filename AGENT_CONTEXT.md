## Project Overview
This project is a Python Flask hotspot management web application that interacts with PostgreSQL and MikroTik routers. It provides administrative and reseller interfaces for managing users, packages, routers, offline voucher codes, and bypass whitelists.

## Key Directories & File Purposes
- `hotspot/`: Hotspot-specific files, primarily `login.html` for client authentication.
- `static/`: Stores static assets like CSS (`style.css`), logos, and favicons.
- `templates/`: Contains Jinja2 HTML templates for staff, reseller, admin, and portal views.
- `app.py`: The main entry point for the Flask application, defining routes, in-memory rate limiting, and background scheduler jobs.
- `database.py`: Handles database connections, tables schema migrations (`init_db()`), offline voucher generation logic, and trusted device queries.
- `mikrotik.py`: Contains logic for interacting with MikroTik routers.

## Common Patterns & Conventions
- **Web Framework**: Flask is used for routing, request handling, and templating.
- **Templating**: Jinja2 for rendering dynamic HTML pages (`.html` files in `templates/`).
- **Authentication**: User sessions (`flask.session`) are used for authenticated access, with password hashing via `werkzeug.security`.
- **Error Handling**: Custom error pages and `flash` messages for user feedback.

## New Features & Database Schema (Added July 2026)
- **Voucher System**: Allows resellers to generate prepaid access code batches (8-character codes like `XXXX-XXXX` using a Base32-style alphabet). 
  - *Business Rules*: Generation cost is deducted from reseller balance instantly. Reseller voucher outstanding limit is checked against a tier-based quota. Vouchers expire in 7 to 180 days (default 30).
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
- **Voucher Generation**: Reseller logs in -> navigates to Vouchers -> selects plan and quantity -> system locks reseller balance, checks quota limits, generates cryptographically random codes, and decrements wallet balance.