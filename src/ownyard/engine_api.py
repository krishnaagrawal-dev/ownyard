from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from ownyard.project import Project


def _jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return value


class Serializable:
    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = _jsonable(self)
        return result


def account_line(account_id: str, identity: str, region: str) -> str:
    """The line every command shows first, so a wrong AWS profile is noticed before any change."""
    return f"AWS account {account_id} as {identity}, region {region}"


@dataclasses.dataclass(frozen=True)
class CostItem(Serializable):
    name: str
    monthly_usd: float
    note: str


@dataclasses.dataclass(frozen=True)
class CostEstimate(Serializable):
    items: list[CostItem]
    total_usd: float


@dataclasses.dataclass(frozen=True)
class PlanResult(Serializable):
    creates: int
    updates: int
    deletes: int
    resources: list[str]
    monthly_cost: CostEstimate
    account_id: str
    identity: str


@dataclasses.dataclass(frozen=True)
class UpResult(Serializable):
    url: str
    service_arn: str
    image: str
    database_endpoint: str | None
    duration_seconds: float
    account_id: str
    identity: str


@dataclasses.dataclass(frozen=True)
class DownResult(Serializable):
    removed: int
    snapshot_id: str | None
    kept: list[str]
    account_id: str
    identity: str


@dataclasses.dataclass(frozen=True)
class StatusResult(Serializable):
    deployed: bool
    url: str | None
    running: int
    desired: int
    database_status: str | None
    account_id: str
    identity: str


@dataclasses.dataclass(frozen=True)
class LogLine(Serializable):
    timestamp: datetime
    stream: str
    message: str


class EngineError(Exception):
    """The only exception an Engine may raise."""

    def __init__(self, code: str, message: str, details: list[str] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details if details is not None else []


class Engine(Protocol):
    def plan(self, project: Project, project_dir: Path) -> PlanResult: ...

    def up(
        self, project: Project, project_dir: Path, on_event: Callable[[str], None]
    ) -> UpResult: ...

    def down(
        self,
        project: Project,
        *,
        delete_database: bool,
        final_snapshot: bool,
        on_event: Callable[[str], None],
    ) -> DownResult: ...

    def status(self, project: Project) -> StatusResult: ...

    def whoami(self, project: Project) -> tuple[str, str]:
        """The AWS account id and caller ARN that a command for this project would use."""
        ...

    def logs(self, project: Project, *, follow: bool, since: timedelta) -> Iterator[LogLine]: ...
