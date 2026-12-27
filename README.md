# SmartStock

SmartStock is a Python pharmaceutical supply-chain management API with a
server-rendered browser interface. The current working milestone includes authentication, a browser dashboard,
product/supplier/warehouse catalogs, and core batch-level inventory operations.
The wider procurement, quality, store, distribution, logistics, finance, and
governance requirements are being added in stages; this is not yet a complete
production pharmaceutical system.
  
### Requirements

- Python 3.11+
- SQLite for local development (configurable for other SQLAlchemy databases)

## Run locally

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

Set `SMARTSTOCK_JWT_SECRET` in `.env` to a unique random value. Set
`SMARTSTOCK_BOOTSTRAP_TOKEN` to a one-time bootstrap secret. Start the API:

```powershell
uvicorn smartstock.main:app --reload
```

Open `http://127.0.0.1:8000/` for the SmartStock browser interface or
`http://127.0.0.1:8000/docs` for the interactive API documentation.

## First administrator

When `SMARTSTOCK_BOOTSTRAP_TOKEN` is configured, call
`POST /api/auth/bootstrap-admin` with the matching token and the first
administrator's email and password. Bootstrap is disabled if the setting is
empty and is rejected after an administrator already exists. Keep the token
private and remove it from the environment after setup.

`POST /api/auth/register` creates a regular viewer account. Sign in at
`POST /api/auth/token`; send the returned bearer token in the `Authorization`
header. All signed-in users can read catalog data; administrators can create
and edit catalog records. Records are deactivated rather than deleted.
The browser UI signs in with an existing account at `/login`; it uses an
HttpOnly session cookie and requires an administrator account for catalog edits.
After signing in, use **Inventory** to receive lots into quarantine, record QA
release/quarantine/recall decisions, reserve stock using FEFO, issue or release
reservations, adjust balances with a reason, and dispatch/receive inter-warehouse
transfers. All stock changes are recorded in an inventory transaction ledger.

## Current API surface

- `POST /api/auth/register`, `POST /api/auth/token`,
  `POST /api/auth/bootstrap-admin`, `GET /api/auth/me`
- `GET|POST /api/products`, `GET|PATCH /api/products/{id}`
- `GET|POST /api/suppliers`, `GET|PATCH /api/suppliers/{id}`
- `GET|POST /api/warehouses`, `GET|PATCH /api/warehouses/{id}`
- `GET /api/inventory/balances`, `GET /api/inventory/expiry-alerts`
- `POST /api/inventory/receipts`, `POST /api/inventory/batches/{id}/release`
- `POST /api/inventory/reservations`, `POST /api/inventory/reservations/{id}/issue`
- `POST /api/inventory/adjustments`, `POST /api/inventory/transfers`
- `GET /api/inventory/transactions`

## Notes

This is a development foundation, not a production-ready regulated system.
Before operational use, add formal migrations, deployment secret management,
rate limiting, backup/recovery procedures, monitoring, and jurisdiction-specific
regulatory controls. Inventory movements should be implemented as immutable,
transactional records with batch eligibility and FEFO rules; do not model stock
as an editable quantity alone.
## CI/CD Pipeline

This project uses GitHub Actions for Continuous Integration.

### Automated Checks

The CI pipeline automatically performs:

- Python environment setup
- Dependency installation
- Code quality checks using Ruff
- Automated testing using pytest

### Branch Protection

The main branch is protected using GitHub branch rules.

Changes are developed in feature branches and
submitted through pull requests.

All required CI checks must pass before merging.
