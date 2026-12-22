# fastapi-postgres

A small FastAPI app that ownyard can deploy to your own AWS account, with a Postgres database.

- `GET /health` returns `{"status": "ok"}` and never touches the database (the load balancer health check).
- `GET /` returns a greeting. `LOG_LEVEL` from `ownyard.toml` sets the app's log level (default `info`).
- `GET /db` runs `select version()` and `select now()` using `DATABASE_URL`; it returns 503 if the database is not reachable.
- `POST /notes` and `GET /notes` write and read a `notes` table, created on first use.

Run these from this directory:

```
ownyard plan             # show what would be created, and the monthly cost estimate
ownyard up               # build the image, deploy, and print the URL (asks to confirm; --yes skips)
ownyard status           # URL, running and desired task counts, database status
ownyard logs             # service logs (--follow to stream, --since 10m to limit)
ownyard down             # remove the service and the resources around it
```

`ownyard plan` estimates this example at about $52.30 a month (us-east-1 prices taken on 2026-12-22, one task running all month). It is an estimate that leaves out load balancer traffic and data transfer.

`ownyard down` keeps the database running, and costing money, unless you pass `--delete-database`.
With it the database is deleted after a final snapshot (skip the snapshot with `--no-final-snapshot`).

Once it is up:

```
curl "$URL/health"
curl "$URL/db"
curl -X POST "$URL/notes" -H 'content-type: application/json' -d '{"text": "hello"}'
curl "$URL/notes"
```

## Tests

`test_app.py` needs no database. From this directory:

```
uv venv .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m pytest -q test_app.py
```
