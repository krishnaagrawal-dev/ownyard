import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import psycopg
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field


def log_level(value: str | None) -> int:
    level = logging.getLevelName((value or "info").upper())
    return level if isinstance(level, int) else logging.INFO


logging.basicConfig(level=log_level(os.environ.get("LOG_LEVEL")))
log = logging.getLogger("app")
_schema_ready = False

_CREATE_NOTES = """
create table if not exists notes (
    id bigserial primary key,
    text text not null,
    created_at timestamptz not null default now()
)
"""


def connect() -> psycopg.Connection[Any]:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    return psycopg.connect(url, connect_timeout=3)


def ensure_schema() -> None:
    """Create the table once per process; a failed attempt is retried by the next caller."""
    global _schema_ready
    if _schema_ready:
        return
    with connect() as conn:
        conn.execute(_CREATE_NOTES)
    _schema_ready = True


def db_unavailable(exc: Exception) -> JSONResponse:
    # Only the exception class is reported: driver messages can echo connection details.
    log.warning("database error: %s", type(exc).__name__)
    return JSONResponse(
        status_code=503, content={"error": "database unavailable", "kind": type(exc).__name__}
    )


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # The health check must pass even when the database is not reachable yet.
    try:
        ensure_schema()
    except Exception as exc:
        log.warning("schema setup skipped: %s", type(exc).__name__)
    yield


app = FastAPI(title="fastapi-postgres", lifespan=lifespan)


class NoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/")
def index() -> dict[str, str]:
    return {"message": "Hello from ownyard", "docs": "/docs"}


@app.get("/db", response_model=None)
def db() -> dict[str, str] | JSONResponse:
    try:
        with connect() as conn:
            version = conn.execute("select version()").fetchone()
            now = conn.execute("select now()").fetchone()
    except Exception as exc:
        return db_unavailable(exc)
    if version is None or now is None:
        return JSONResponse(status_code=503, content={"error": "database unavailable"})
    return {"version": str(version[0]), "now": now[0].isoformat()}


@app.post("/notes", status_code=201, response_model=None)
def create_note(note: NoteIn) -> dict[str, Any] | JSONResponse:
    try:
        ensure_schema()
        with connect() as conn:
            row = conn.execute(
                "insert into notes (text) values (%s) returning id, created_at", (note.text,)
            ).fetchone()
    except Exception as exc:
        return db_unavailable(exc)
    if row is None:
        return JSONResponse(status_code=503, content={"error": "database unavailable"})
    return {"id": row[0], "text": note.text, "created_at": row[1].isoformat()}


@app.get("/notes", response_model=None)
def list_notes() -> list[dict[str, Any]] | JSONResponse:
    try:
        ensure_schema()
        with connect() as conn:
            rows = conn.execute(
                "select id, text, created_at from notes order by id desc limit 100"
            ).fetchall()
    except Exception as exc:
        return db_unavailable(exc)
    return [{"id": r[0], "text": r[1], "created_at": r[2].isoformat()} for r in rows]
