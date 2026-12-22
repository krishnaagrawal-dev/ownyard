"""Helpers for the Railway import tests: tree builders, a fake GraphQL poster, markers."""

from __future__ import annotations

import io
import json
import re
import secrets
import urllib.error
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from typer.testing import CliRunner, Result

from ownyard import cli
from ownyard.importers import railway_api as api
from ownyard.importers.model import (
    RailwayDomain,
    RailwayProject,
    RailwayService,
    RailwayVariable,
    RailwayVolume,
)

FIXTURES = Path(__file__).parent / "fixtures" / "railway"
_MARKER_RE = re.compile(r"@marker:([A-Za-z0-9_]+)")

PG_IMAGE = "ghcr.io/railwayapp-templates/postgres-ssl:16"


def variables(**values: str) -> tuple[RailwayVariable, ...]:
    return tuple(RailwayVariable(k, v) for k, v in values.items())


def svc(
    name: str = "api",
    *,
    sid: str | None = None,
    domains: tuple[RailwayDomain, ...] | None = None,
    **fields: Any,
) -> RailwayService:
    """A web service by default: it has one Railway domain and a Dockerfile builder."""
    if domains is None:
        domains = (RailwayDomain(f"{name}.example.test", custom=False),)
    fields.setdefault("builder", "DOCKERFILE")
    return RailwayService(id=sid or f"id-{name}", name=name, domains=domains, **fields)


def postgres(name: str = "Postgres", image: str = PG_IMAGE) -> RailwayService:
    return RailwayService(id=f"id-{name}", name=name, image=image)


def tree(*services: RailwayService, **fields: Any) -> RailwayProject:
    fields.setdefault("name", "shop")
    fields.setdefault("environment", "production")
    return RailwayProject(source="api", services=tuple(services), **fields)


def volume(name: str, service: RailwayService | None, path: str = "/data") -> RailwayVolume:
    return RailwayVolume(name=name, mount_path=path, service_id=service.id if service else None)


def load_fixture(name: str) -> tuple[dict[str, Any], dict[str, str]]:
    """A recorded-shape API dataset. Each "@marker:NAME" becomes a unique random string."""
    markers: dict[str, str] = {}

    def substitute(m: re.Match[str]) -> str:
        return markers.setdefault(m.group(1), f"mk{secrets.token_hex(8)}")

    text = _MARKER_RE.sub(substitute, (FIXTURES / name).read_text(encoding="utf-8"))
    data: dict[str, Any] = json.loads(text)
    return data, markers


class FakeRailway:
    """Stands in for the GraphQL post function. Answers from a dataset shaped like the API."""

    def __init__(self, dataset: Mapping[str, Any], *, page_size: int = 100) -> None:
        self.dataset = dataset
        self.page_size = page_size
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # query kind -> a raw answer to give instead of the data
        self.answers: dict[str, dict[str, Any]] = {}

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.calls]

    def __call__(self, query: str, variables: Mapping[str, Any]) -> dict[str, Any]:
        kind = {
            api.Q_PROJECT_TOKEN: "token",
            api.Q_PROJECT: "project",
            api.Q_INSTANCES: "instances",
            api.Q_VOLUMES: "volumes",
            api.Q_CONFIG: "config",
            api.Q_VARIABLES: "variables",
        }[query]
        self.calls.append((kind, dict(variables)))
        if kind in self.answers:
            return self.answers[kind]
        project = self.dataset["project"]
        if kind == "token":
            return {"data": {"projectToken": {"projectId": project["id"], "environmentId": "e1"}}}
        if kind == "project":
            nodes = project["environments"]
            conn = self._connection(nodes, variables.get("after"))
            return {
                "data": {
                    "project": {"id": project["id"], "name": project["name"], "environments": conn}
                }
            }
        if kind == "instances":
            conn = self._connection(self.dataset["instances"], variables.get("after"))
            return {"data": {"environment": {"serviceInstances": conn}}}
        if kind == "volumes":
            conn = self._connection(self.dataset.get("volumes", []), variables.get("after"))
            return {"data": {"environment": {"volumeInstances": conn}}}
        if kind == "config":
            return {"data": {"environment": {"config": self.dataset.get("config", {})}}}
        values = self.dataset["variables"].get(variables["s"])
        if values is None:
            return {"errors": [{"message": "Not Authorized"}], "data": None}
        return {"data": {"variables": values}}

    def _connection(self, nodes: list[Any], after: str | None) -> dict[str, Any]:
        start = int(after) if after else 0
        end = start + self.page_size
        return {
            "edges": [{"node": n} for n in nodes[start:end]],
            "pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)},
        }


def collect_strings(value: Any) -> str:
    """Everything in a JSON-like value as one string, for searching."""
    return json.dumps(value, default=str)


# command-line helpers (kept here so these tests do not depend on test_cli.py)

_runner = CliRunner()


def invoke(*args: str) -> Result:
    result = _runner.invoke(cli.app, list(args))
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result


def success(result: Result, command: str = "import railway") -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    env = json.loads(result.stdout)
    assert set(env) == {"ok", "command", "data"}
    assert env["ok"] is True and env["command"] == command
    data: dict[str, Any] = env["data"]
    return data


def failure(result: Result, code: str, exit_code: int) -> dict[str, Any]:
    assert result.exit_code == exit_code, result.output
    env = json.loads(result.stdout)
    assert set(env) == {"ok", "command", "error"}
    assert env["ok"] is False and env["command"] == "import railway"
    assert set(env["error"]) == {"code", "message", "details"}
    assert env["error"]["code"] == code
    assert all(isinstance(d, dict) and "message" in d for d in env["error"]["details"])
    error: dict[str, Any] = env["error"]
    return error


# a stand-in for urllib's opener, for the real poster


class Reply:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> Reply:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]


class Opener:
    def __init__(self, result: bytes | BaseException) -> None:
        self.result = result
        self.requests: list[Any] = []
        self.timeouts: list[float] = []

    def __call__(self, request: Any, timeout: float) -> Reply:
        self.requests.append(request)
        self.timeouts.append(timeout)
        if isinstance(self.result, BaseException):
            raise self.result
        return Reply(self.result)


def http_error(code: int, body: bytes = b"") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x.test", code, "msg", {}, io.BytesIO(body))  # type: ignore[arg-type]
