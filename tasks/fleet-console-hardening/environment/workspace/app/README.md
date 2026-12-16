# Fleet Console

Multi-tenant IoT fleet management API (FastAPI + SQLite).

## Layout

```
fleet/
  api/            HTTP layer
    v2/           current API (/api/v2)
    v1/           legacy API kept for the old dashboard (/api/v1)
    device/       device-facing API (/device/v1), authenticated with device tokens
    deps.py       request authentication / dependencies
    middleware.py CORS, security headers, access logging
    errors.py     error -> JSON mapping
  services/       business logic (one module per domain)
  security/       passwords, JWT tokens, egress policy, firmware signing
  schemas/        pydantic request models
  worker/         background job worker (exports, webhooks, firmware import, …)
  devsvc/         local stand-ins for cloud services (metadata, firmware mirror,
                  partner sandbox) used in dev and test
  cli.py          fleetctl operator CLI
  supervisor.py   starts API + worker + dev services in one container
  config.py       settings (env vars prefixed FLEET_)
  db.py           SQLite helpers
  schema.sql      database schema
  seed.py         demo data
```

## Running

```bash
pip install -r requirements.txt
bash ../run_dev.sh          # or: python -m fleet.supervisor
```

The API serves OpenAPI docs at `/docs`. See `../docs/` for the product and API
reference.

## Roles

Tenant users have one of four roles (increasing privilege): `viewer`,
`operator`, `admin`, `owner`. A separate **platform** tenant holds platform
administrators who operate the service itself.
