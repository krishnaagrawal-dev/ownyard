from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, Self

import tomli_w
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import ErrorDetails

NAME_PATTERN = r"^[a-z][a-z0-9-]{1,22}[a-z0-9]$"
_NAME_RE = re.compile(NAME_PATTERN)
_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-[0-9]+$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
KEY_PATTERN = r"^[a-z]([a-z0-9-]{0,14}[a-z0-9])?$"
_KEY_RE = re.compile(KEY_PATTERN)
_DB_VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")
DEFAULT_DB_ENV_VAR = "DATABASE_URL"

# Memory (MiB) allowed for each cpu value; ECS Express Mode documents 512 to 8192.
FARGATE_MEMORY: dict[int, tuple[int, ...]] = {
    256: (512, 1024, 2048),
    512: tuple(range(1024, 4096 + 1, 1024)),
    1024: tuple(range(2048, 8192 + 1, 1024)),
    2048: tuple(range(4096, 8192 + 1, 1024)),
    4096: (8192,),
}


@dataclass(frozen=True)
class Problem:
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        # A problem with no path is about the file as a whole.
        if not self.path:
            return {"message": self.message}
        return {"path": self.path, "message": self.message}


class ProjectError(Exception):
    def __init__(self, problems: list[Problem], code: str = "invalid_project") -> None:
        n = len(problems)
        super().__init__(f"{n} problem{'s' if n != 1 else ''} found in the project file")
        self.problems = problems
        self.code = code


Loc = tuple[str | int, ...]


class _Invalid(ValueError):
    """A validator error that points below the field it ran on (and may carry several)."""

    def __init__(self, items: list[tuple[Loc, str]]) -> None:
        super().__init__("; ".join(msg for _, msg in items))
        self.items = items


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Budget(_Model):
    monthly_usd: float = Field(gt=0)
    alert_email: str

    @field_validator("alert_email")
    @classmethod
    def _email(cls, v: str) -> str:
        if not _EMAIL_RE.match(v):
            raise ValueError("must be an email address")
        return v


class Service(_Model):
    type: Literal["web"] = "web"
    dockerfile: str = "Dockerfile"
    context: str = "."
    port: int = Field(ge=1, le=65535)
    health_check_path: str = "/health"
    cpu: Literal[256, 512, 1024, 2048, 4096] = 256
    memory: int = Field(default=512, validate_default=True)
    min_instances: int = Field(default=1, ge=1)
    max_instances: int = Field(default=2, le=20, validate_default=True)
    env: dict[str, str] = {}
    secrets: list[str] = []

    @field_validator("dockerfile", "context")
    @classmethod
    def _inside_project_dir(cls, v: str) -> str:
        win = PureWindowsPath(v)
        if not v:
            raise ValueError("must not be empty")
        if v.startswith(("/", "\\")) or win.drive or win.root:
            raise ValueError("must be a relative path, not an absolute one")
        if ".." in re.split(r"[\\/]", v):
            raise ValueError("must stay inside the project directory (no '..')")
        return v

    @field_validator("health_check_path")
    @classmethod
    def _health_path(cls, v: str) -> str:
        if not v.startswith("/"):
            raise ValueError("must start with '/'")
        return v

    @field_validator("memory")
    @classmethod
    def _memory_fits_cpu(cls, v: int, info: ValidationInfo) -> int:
        cpu = info.data.get("cpu")
        if cpu is not None and v not in FARGATE_MEMORY[cpu]:
            allowed = ", ".join(str(m) for m in FARGATE_MEMORY[cpu])
            raise ValueError(f"{v} MiB is not valid with cpu {cpu}; use one of {allowed}")
        return v

    @field_validator("max_instances")
    @classmethod
    def _max_at_least_min(cls, v: int, info: ValidationInfo) -> int:
        lo = info.data.get("min_instances")
        if lo is not None and v < lo:
            raise ValueError(f"must be >= min_instances ({lo})")
        return v

    @field_validator("env")
    @classmethod
    def _env_keys(cls, v: dict[str, str]) -> dict[str, str]:
        bad: list[tuple[Loc, str]] = [
            ((k,), f"{k!r} is not a valid variable name") for k in v if not _ENV_KEY_RE.match(k)
        ]
        if bad:
            raise _Invalid(bad)
        return v

    @field_validator("secrets")
    @classmethod
    def _secret_names(cls, v: list[str]) -> list[str]:
        bad: list[tuple[Loc, str]] = [
            ((i,), f"{name!r} is not a valid variable name")
            for i, name in enumerate(v)
            if not _ENV_KEY_RE.match(name)
        ]
        if bad:
            raise _Invalid(bad)
        return v


class Database(_Model):
    engine: Literal["postgres"] = "postgres"
    version: str = "16"
    instance: str = "db.t4g.micro"
    storage_gb: int = Field(default=20, ge=20, le=1000)
    env_var: str = DEFAULT_DB_ENV_VAR

    @field_validator("version")
    @classmethod
    def _version(cls, v: str) -> str:
        if not _DB_VERSION_RE.match(v):
            raise ValueError("must be a version number such as 16 or 16.4")
        return v

    @field_validator("instance")
    @classmethod
    def _instance(cls, v: str) -> str:
        if not v.startswith("db."):
            raise ValueError("must be an RDS instance class starting with 'db.'")
        return v

    @field_validator("env_var")
    @classmethod
    def _env_var_name(cls, v: str) -> str:
        if not _ENV_KEY_RE.match(v):
            raise ValueError("must be a valid variable name")
        return v


class Project(_Model):
    name: str
    region: str
    budget: Budget | None = None
    service: dict[str, Service]
    database: dict[str, Database] = {}

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError(
                f"must match {NAME_PATTERN} (3 to 24 characters: lowercase letters, digits "
                "and hyphens, starting with a letter and not ending with a hyphen)"
            )
        return v

    @field_validator("region")
    @classmethod
    def _region(cls, v: str) -> str:
        if not _REGION_RE.match(v):
            raise ValueError("must be an AWS region name such as us-east-1")
        return v

    @model_validator(mode="after")
    def _cross_checks(self) -> Self:
        found = cross_checks(self.model_dump())
        if found:
            raise _Invalid(found)
        return self


def cross_checks(data: Any) -> list[tuple[Loc, str]]:
    """Rules that compare several parts of the file.

    Works on raw TOML data, tolerating malformed parts, so that one bad key does not hide
    a collision elsewhere. Parts that are not usable (an `env` that is not a table) are skipped.
    """
    root = _table(data)
    services, databases = root.get("service"), root.get("database")
    found: list[tuple[Loc, str]] = []
    if isinstance(services, dict) and len(services) != 1:
        found.append(
            (("service",), f"exactly one service is supported in v0.1, found {len(services)}")
        )
    if isinstance(databases, dict) and len(databases) > 1:
        found.append(
            (("database",), f"at most one database is supported in v0.1, found {len(databases)}")
        )
    for kind, table in (("service", services), ("database", databases)):
        found.extend(
            ((kind, key), f"key must match {KEY_PATTERN}")
            for key in _table(table)
            if not _KEY_RE.match(key)
        )
    db_vars = [
        (key, db.get("env_var", DEFAULT_DB_ENV_VAR))
        for key, db in ((k, _table(v)) for k, v in _table(databases).items())
        if isinstance(db.get("env_var", DEFAULT_DB_ENV_VAR), str)
    ]
    for svc_name, svc_raw in _table(services).items():
        svc = _table(svc_raw)
        env = _table(svc.get("env"))
        secrets = svc.get("secrets")
        seen: set[str] = set()
        for i, name in enumerate(secrets if isinstance(secrets, list) else []):
            if not isinstance(name, str):
                continue
            if name in env:
                found.append(
                    (("service", svc_name, "secrets", i), f"secret {name} is also set in env")
                )
            if name in seen:
                found.append((("service", svc_name, "secrets", i), f"duplicate secret {name}"))
            seen.add(name)
            found.extend(
                (
                    ("database", db_key, "env_var"),
                    f"{name} is also listed in service.{svc_name}.secrets",
                )
                for db_key, env_var in db_vars
                if name == env_var
            )
        found.extend(
            (("database", db_key, "env_var"), f"{env_var} is also set in service.{svc_name}.env")
            for db_key, env_var in db_vars
            if env_var in env
        )
    return list(dict.fromkeys(found))


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _from_pydantic(exc: ValidationError) -> list[Problem]:
    problems: list[Problem] = []
    for err in exc.errors():
        loc = err["loc"]
        cause = err.get("ctx", {}).get("error")
        if isinstance(cause, _Invalid) and not loc:
            continue  # the model-level cross checks; _parse runs them on the raw data
        if isinstance(cause, _Invalid):
            problems.extend(Problem(_dotted((*loc, *sub)), msg) for sub, msg in cause.items)
        else:
            problems.append(Problem(_dotted(loc), _message(err, cause)))
    return problems


def _dotted(loc: Loc) -> str:
    return ".".join(str(p) for p in loc)


def _message(err: ErrorDetails, cause: Any) -> str:
    kind = err["type"]
    if kind == "extra_forbidden":
        return "unknown key"
    if kind == "missing":
        return "is required"
    if isinstance(cause, ValueError):
        return str(cause)
    return err["msg"]


def _parse(path: Path) -> tuple[Project | None, list[Problem], str]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, [Problem("", f"{path} not found")], "file_not_found"
    except OSError as e:
        return None, [Problem("", f"cannot read {path}: {e.strerror or e}")], "file_unreadable"
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        return None, [Problem("", f"invalid TOML: {e}")], "invalid_project"
    try:
        project = Project.model_validate(data)
    except ValidationError as e:
        problems = _from_pydantic(e)
    else:
        problems = []
    problems.extend(Problem(_dotted(loc), msg) for loc, msg in cross_checks(data))
    if problems:
        return None, problems, "invalid_project"
    return project, [], ""


def load_project(path: Path) -> Project:
    project, problems, code = _parse(path)
    if project is None:
        raise ProjectError(problems, code)
    return project


def validate_file(path: Path) -> list[Problem]:
    return _parse(path)[1]


def dump_project(project: Project) -> str:
    data = project.model_dump(exclude_none=True)
    # An empty table reads as noise in a file people open; the defaults restore it on load.
    if not data.get("database"):
        data.pop("database", None)
    for service in data["service"].values():
        if not service.get("env"):
            service.pop("env", None)
    return tomli_w.dumps(data)


def default_name(dirname: str) -> str:
    """Turn a directory name into a valid project name, or "myapp" if nothing usable is left."""
    name = re.sub(r"[^a-z0-9]+", "-", dirname.lower()).strip("-")
    if name[:1].isdigit():
        name = f"app-{name}"
    name = name[:24].rstrip("-")
    return name if _NAME_RE.match(name) else "myapp"


_STARTER = """\
# ownyard project file. Edit, then run: ownyard validate

name = "{name}"
region = "us-east-1"

# Optional spending alert, by email at 80% and 100% of the monthly amount.
# [budget]
# monthly_usd = 60
# alert_email = "you@example.com"

[service.web]
type = "web"
dockerfile = "Dockerfile"
context = "."
port = 8000
health_check_path = "/health"
cpu = 256
memory = 512
min_instances = 1
max_instances = 2
env = {{ LOG_LEVEL = "info" }}
# Names only. Values are stored in AWS Secrets Manager, never in this file.
secrets = []

# Remove this table if the service does not need a database.
[database.main]
engine = "postgres"
version = "16"
instance = "db.t4g.micro"
storage_gb = 20
env_var = "DATABASE_URL"
"""


def starter_toml(name: str) -> str:
    if not _NAME_RE.match(name):
        raise ProjectError([Problem("name", f"{name!r} must match {NAME_PATTERN}")])
    return _STARTER.format(name=name)
