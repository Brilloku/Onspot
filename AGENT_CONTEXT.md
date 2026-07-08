## Project Overview
This project is a Python Flask web application designed for hotspot management, likely interacting with MikroTik routers. It provides administrative and reseller interfaces for managing users, packages, and routers.

## Key Directories & File Purposes
- `hotspot/`: Hotspot-specific files, primarily `login.html` for client authentication.
- `static/`: Stores static assets like CSS (`style.css`) and favicons.
- `templates/`: Contains Jinja2 HTML templates for various application views (admin, reseller, general).
- `app.py`: The main entry point for the Flask application, defining routes and core logic.
- `database.py`: Handles database connections and queries, likely for PostgreSQL.
- `mikrotik.py`: Contains logic for interacting with MikroTik routers.

## Common Patterns & Conventions
- **Web Framework**: Flask is used for routing, request handling, and templating.
- **Templating**: Jinja2 for rendering dynamic HTML pages (`.html` files in `templates/`).
- **Authentication**: User sessions (`flask.session`) are used for authenticated access, with password hashing via `werkzeug.security`.
- **Error Handling**: Custom error pages and `flash` messages for user feedback.

## Dependencies & Config
- **Key Dependencies**: `flask`, `requests`, `gunicorn`, `psycopg2-binary` (PostgreSQL driver), `apscheduler`.
- **Configuration**: 
  - `config.py`: Defines application-wide settings, often loaded from environment variables (e.g., `DATABASE_URL`, `PAYSTACK_SECRET_KEY`).
  - `render.yaml`: Deployment configuration for the Render platform, including environment variable setup.
  - `requirements.txt`: Lists all Python dependencies.

## Workflow Examples
- **User Login**: User accesses `/login` (via `hotspot/login.html` for clients or `admin_login.html`/`reseller_login.html` for staff) -> `app.py` route processes credentials -> `database.py` verifies -> `flask.session` established.
- **Reseller Onboarding**: New reseller accesses `reseller_signup.html` -> submits details -> `app.py` creates account -> `reseller_onboarding.html` guides setup.
- **MikroTik Router Management**: Admin/Reseller adds/modifies router details via web interface -> `app.py` calls functions in `mikrotik.py` to interact with the router's API.

## Constraints & Gotchas
- **Environment Variables**: Critical configuration (database URL, API keys) relies heavily on environment variables; ensure these are properly set.
- **Database Schema**: Expect PostgreSQL, with schema defined by `database.py` interactions. Ensure schema migrations are handled (though no explicit tools are visible).
- **MikroTik API**: Interaction with MikroTik routers requires careful handling of their API, authentication, and potential network latency. Error handling for these external calls is crucial.