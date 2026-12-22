from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ownyard.engine_api import (
    CostEstimate,
    CostItem,
    DownResult,
    LogLine,
    PlanResult,
    StatusResult,
    UpResult,
)
from ownyard.project import Project

ACCOUNT = "123456789012"
IDENTITY = "arn:aws:iam::123456789012:user/dev"

PLAN = PlanResult(
    creates=7,
    updates=1,
    deletes=0,
    resources=["aws:ecr/repository:app", "aws:rds/instance:main"],
    monthly_cost=CostEstimate(
        items=[
            CostItem("Fargate service", 9.01, "1 task, 0.25 vCPU, 0.5 GiB"),
            CostItem("RDS db.t4g.micro", 12.41, "20 GB"),
        ],
        total_usd=21.42,
    ),
    account_id=ACCOUNT,
    identity=IDENTITY,
)
UP = UpResult(
    url="https://myapp.example.com",
    service_arn="arn:aws:ecs:us-east-1:123456789012:service/myapp",
    image="123456789012.dkr.ecr.us-east-1.amazonaws.com/myapp:abcdef012345",
    database_endpoint="myapp.abc.us-east-1.rds.amazonaws.com:5432",
    duration_seconds=95.4,
    account_id=ACCOUNT,
    identity=IDENTITY,
)
DOWN = DownResult(
    removed=9,
    snapshot_id="myapp-final-1",
    kept=["state bucket"],
    account_id=ACCOUNT,
    identity=IDENTITY,
)
STATUS = StatusResult(
    deployed=True,
    url="https://myapp.example.com",
    running=2,
    desired=2,
    database_status="available",
    account_id=ACCOUNT,
    identity=IDENTITY,
)
LOGS = [
    LogLine(datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC), "stdout", "listening on 8000"),
    LogLine(datetime(2026, 12, 22, 10, 0, 5, tzinfo=UTC), "stderr", "slow query"),
]


class FakeEngine:
    """Records every call as (method, kwargs) and returns canned results."""

    def __init__(
        self,
        *,
        plan: PlanResult = PLAN,
        up: UpResult = UP,
        down: DownResult = DOWN,
        status: StatusResult = STATUS,
        logs: list[LogLine] | None = None,
        raises: dict[str, Exception] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._plan = plan
        self._up = up
        self._down = down
        self._status = status
        self._logs = LOGS if logs is None else logs
        self._raises = raises or {}

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def kwargs(self, method: str) -> dict[str, Any]:
        (found,) = [kw for name, kw in self.calls if name == method]
        return found

    def _record(self, method: str, **kwargs: Any) -> None:
        self.calls.append((method, kwargs))
        if method in self._raises:
            raise self._raises[method]

    def plan(self, project: Project, project_dir: Path) -> PlanResult:
        self._record("plan", project=project, project_dir=project_dir)
        return self._plan

    def up(self, project: Project, project_dir: Path, on_event: Callable[[str], None]) -> UpResult:
        self._record("up", project=project, project_dir=project_dir)
        on_event("building image")
        on_event("deploying")
        return self._up

    def down(
        self,
        project: Project,
        *,
        delete_database: bool,
        final_snapshot: bool,
        on_event: Callable[[str], None],
    ) -> DownResult:
        self._record(
            "down", project=project, delete_database=delete_database, final_snapshot=final_snapshot
        )
        on_event("removing resources")
        return self._down

    def status(self, project: Project) -> StatusResult:
        self._record("status", project=project)
        return self._status

    def whoami(self, project: Project) -> tuple[str, str]:
        self._record("whoami", project=project)
        return ACCOUNT, IDENTITY

    def logs(self, project: Project, *, follow: bool, since: timedelta) -> Iterator[LogLine]:
        self._record("logs", project=project, follow=follow, since=since)
        return iter(self._logs)
