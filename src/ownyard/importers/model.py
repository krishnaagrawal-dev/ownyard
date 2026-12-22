"""What the Railway loaders hand to the pure mapping, and what the mapping reports back."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(frozen=True)
class RailwayVariable:
    name: str
    # Never shown or logged; repr=False keeps it out of tracebacks and test output too.
    value: str = field(repr=False)


@dataclass(frozen=True)
class RailwayDomain:
    domain: str
    custom: bool
    target_port: int | None = None


@dataclass(frozen=True)
class RailwayVolume:
    name: str
    mount_path: str
    service_id: str | None


@dataclass(frozen=True)
class RailwayService:
    id: str
    name: str
    builder: str | None = None  # NIXPACKS, RAILPACK, DOCKERFILE, HEROKU, PAKETO
    dockerfile_path: str | None = None
    root_directory: str | None = None
    image: str | None = None  # the image a service deploys without a build
    repo: str | None = None
    has_start_command: bool = False  # the command itself may hold a secret, so only a flag
    healthcheck_path: str | None = None
    cron_schedule: str | None = None
    replicas: int | None = None
    region: str | None = None
    domains: tuple[RailwayDomain, ...] = ()
    variables: tuple[RailwayVariable, ...] = ()


@dataclass(frozen=True)
class RailwayProject:
    source: Literal["api", "file"]
    name: str | None
    environment: str | None
    services: tuple[RailwayService, ...]
    volumes: tuple[RailwayVolume, ...] = ()
    # A config file says nothing about domains, so "no domain means worker" cannot apply.
    domains_known: bool = True
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class NotImported:
    what: str
    why: str

    def to_dict(self) -> dict[str, str]:
        return {"what": self.what, "why": self.why}


@dataclass
class ImportReport:
    imported: list[str] = field(default_factory=list)
    not_imported: list[NotImported] = field(default_factory=list)
    needs_action: list[str] = field(default_factory=list)
    secret_commands: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "imported": list(self.imported),
            "not_imported": [n.to_dict() for n in self.not_imported],
            "needs_action": list(self.needs_action),
            "secret_commands": list(self.secret_commands),
            "notes": list(self.notes),
        }
