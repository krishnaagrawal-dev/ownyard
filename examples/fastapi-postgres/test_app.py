import logging
import secrets
from collections.abc import Iterator
from typing import Any

import pytest
from app import main
from app.main import app
from fastapi.testclient import TestClient

# Generated per run so no credential-like literal lives in the file.
MARKER = secrets.token_hex(8)
URL = f"postgresql://appuser:{MARKER}@127.0.0.1:1/appdb"


@pytest.fixture(autouse=True)
def fresh_schema_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "_schema_ready", False)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def test_health_does_not_need_the_database(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setenv("DATABASE_URL", URL)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_index(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    assert "message" in r.json()


def test_db_failure_is_503_and_does_not_leak_the_url(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setenv("DATABASE_URL", URL)
    r = client.get("/db")
    assert r.status_code == 503
    for secret in (MARKER, URL, "127.0.0.1"):
        assert secret not in r.text


def test_db_without_database_url_is_503(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    r = client.get("/db")
    assert r.status_code == 503
    assert r.json()["error"] == "database unavailable"


def test_notes_without_database_is_503(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    monkeypatch.setenv("DATABASE_URL", URL)
    assert client.get("/notes").status_code == 503
    assert client.post("/notes", json={"text": "hi"}).status_code == 503
    assert MARKER not in client.get("/notes").text


def test_failed_schema_setup_does_not_set_the_flag(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setenv("DATABASE_URL", URL)
    with pytest.raises(Exception):  # noqa: B017
        main.ensure_schema()
    assert main._schema_ready is False
    assert client.get("/notes").status_code == 503
    assert main._schema_ready is False


def test_schema_setup_runs_once_after_it_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeConn:
        def __enter__(self) -> "FakeConn":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def execute(self, sql: str) -> None:
            calls.append(sql)

    monkeypatch.setattr(main, "connect", lambda: FakeConn())
    main.ensure_schema()
    main.ensure_schema()
    assert len(calls) == 1
    assert main._schema_ready is True


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, logging.INFO),
        ("", logging.INFO),
        ("info", logging.INFO),
        ("DEBUG", logging.DEBUG),
        ("warning", logging.WARNING),
        ("nonsense", logging.INFO),
        ("10", logging.INFO),
    ],
)
def test_log_level_falls_back_to_info(value: Any, expected: int) -> None:
    assert main.log_level(value) == expected
