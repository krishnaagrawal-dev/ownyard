"""Loader for a Railway config-as-code file (railway.json or railway.toml)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

from ownyard.importers.model import RailwayProject, RailwayService
from ownyard.output import EXIT_USAGE, CommandError

CONFIG_NAMES = ("railway.json", "railway.toml")


def discover_config(directory: Path) -> tuple[Path, list[str]]:
    """The config file in a directory, and a note when both formats exist."""
    found = [directory / n for n in CONFIG_NAMES if (directory / n).is_file()]
    if not found:
        raise CommandError(
            "file_not_found",
            f"no RAILWAY_TOKEN or RAILWAY_API_TOKEN is set and {directory} has no "
            "railway.json or railway.toml",
            ["Set a token to read the project from Railway, or use --config PATH."],
            exit_code=EXIT_USAGE,
        )
    notes = []
    if len(found) > 1:
        notes.append(f"Both railway.json and railway.toml exist; read {found[0].name}.")
    return found[0], notes


def deploy_replicas(deploy: Any) -> int | None:
    """Replica count from a deploy table: numReplicas, or the sum over multiRegionConfig."""
    if not isinstance(deploy, dict):
        return None
    n = deploy.get("numReplicas")
    if isinstance(n, int) and not isinstance(n, bool):
        return n
    regions = deploy.get("multiRegionConfig")
    if isinstance(regions, dict):
        counts = [
            r["numReplicas"]
            for r in regions.values()
            if isinstance(r, dict)
            and isinstance(r.get("numReplicas"), int)
            and not isinstance(r["numReplicas"], bool)
        ]
        return sum(counts) if counts else None
    return None


def deploy_region(deploy: Any) -> str | None:
    if not isinstance(deploy, dict):
        return None
    region = deploy.get("region")
    if isinstance(region, str) and region:
        return region
    regions = deploy.get("multiRegionConfig")
    if isinstance(regions, dict) and regions:
        return ", ".join(sorted(str(k) for k in regions))
    return None


def load_config_file(path: Path, notes: list[str] | None = None) -> RailwayProject:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise CommandError("file_not_found", f"{path} not found", exit_code=EXIT_USAGE) from None
    except OSError as e:
        raise CommandError(
            "file_unreadable", f"cannot read {path}: {e.strerror or e}", exit_code=EXIT_USAGE
        ) from None
    data = _parse(raw, path)
    build, deploy = _table(data.get("build")), _table(data.get("deploy"))
    all_notes = list(notes or [])
    if "environments" in data:
        all_notes.append(f"Per-environment overrides in {path.name} were not applied.")
    service = RailwayService(
        id="config",
        name=path.name,
        builder=_text(build.get("builder")),
        dockerfile_path=_text(build.get("dockerfilePath")),
        has_start_command=bool(deploy.get("startCommand")),
        healthcheck_path=_text(deploy.get("healthcheckPath")),
        cron_schedule=_text(deploy.get("cronSchedule")),
        replicas=deploy_replicas(deploy),
        region=deploy_region(deploy),
    )
    return RailwayProject(
        source="file",
        name=path.resolve().parent.name,
        environment=None,
        services=(service,),
        domains_known=False,
        notes=tuple(all_notes),
    )


def _parse(raw: bytes, path: Path) -> dict[str, Any]:
    kind = path.suffix.lower()
    try:
        text = raw.decode("utf-8")
        data = tomllib.loads(text) if kind == ".toml" else json.loads(text)
    except (ValueError, UnicodeDecodeError) as e:
        # TOML and JSON decode errors name a position, never the content.
        label = "TOML" if kind == ".toml" else "JSON"
        raise CommandError(
            "invalid_usage", f"{path} is not valid {label}: {e}", exit_code=EXIT_USAGE
        ) from None
    if not isinstance(data, dict):
        raise CommandError("invalid_usage", f"{path} must hold one object", exit_code=EXIT_USAGE)
    return data


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
