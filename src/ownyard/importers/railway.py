"""`ownyard import railway`: choose the source, map, and write ownyard.toml."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ownyard.importers.model import ImportReport, RailwayProject
from ownyard.importers.railway_api import Poster, TokenKind, load_api, make_poster
from ownyard.importers.railway_file import discover_config, load_config_file
from ownyard.importers.railway_map import DEFAULT_REGION, MapOptions, map_project, validate_options
from ownyard.output import EXIT_USAGE, CommandError
from ownyard.project import Project, dump_project, validate_file

DEFAULT_ENVIRONMENT = "production"
# The first is a project token, the second an account or workspace token.
TOKEN_VARS: tuple[tuple[str, TokenKind], ...] = (
    ("RAILWAY_TOKEN", "project"),
    ("RAILWAY_API_TOKEN", "account"),
)


@dataclass(frozen=True)
class ImportOptions:
    out: Path
    force: bool = False
    name: str | None = None
    region: str = DEFAULT_REGION
    plain: tuple[str, ...] = ()
    project: str | None = None
    environment: str | None = None
    service: str | None = None
    config: Path | None = None


@dataclass(frozen=True)
class ImportResult:
    path: str
    source: str
    report: ImportReport

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "source": self.source, **self.report.to_dict()}


def run_import(
    opts: ImportOptions, environ: Mapping[str, str], post: Poster | None = None
) -> ImportResult:
    """Import a Railway project. `post` replaces the real network call (used by tests)."""
    token, token_var, kind = _find_token(environ)
    try:
        return _run(opts, token, token_var, kind, post)
    except CommandError as exc:
        raise _scrubbed(exc, token) from None


def _run(
    opts: ImportOptions,
    token: str | None,
    token_var: str,
    kind: TokenKind,
    post: Poster | None,
) -> ImportResult:
    # Before anything slow or remote: refuse to overwrite, and reject bad options.
    _refuse_existing(opts.out, opts.force)
    validate_options(opts.name, opts.region)
    map_opts = MapOptions(
        name=opts.name,
        region=opts.region,
        plain=frozenset(opts.plain),
        service=opts.service,
    )
    tree = _load(opts, token, token_var, kind, post)
    project, report = map_project(tree, map_opts)
    _write(project, opts.out, opts.force)
    return ImportResult(str(opts.out), tree.source, report)


def _load(
    opts: ImportOptions,
    token: str | None,
    token_var: str,
    kind: TokenKind,
    post: Poster | None,
) -> RailwayProject:
    if token is None or opts.config is not None:
        stray = [
            flag
            for flag, value in (
                ("--project", opts.project),
                ("--environment", opts.environment),
                ("--service", opts.service),
            )
            if value is not None
        ]
        if stray:
            raise CommandError(
                "invalid_usage",
                f"{_flag_list(stray)} only {'applies' if len(stray) == 1 else 'apply'} when "
                "reading from Railway: "
                "set RAILWAY_TOKEN or RAILWAY_API_TOKEN and leave out --config",
                exit_code=EXIT_USAGE,
            )
        notes: list[str] = []
        if opts.config is not None:
            path = opts.config
        else:
            path, notes = discover_config(opts.out.resolve().parent)
        return load_config_file(path, notes)
    if kind == "account" and opts.project is None:
        raise CommandError(
            "invalid_usage",
            "--project is required with RAILWAY_API_TOKEN",
            exit_code=EXIT_USAGE,
        )
    send = post or make_poster(token, kind, token_var=token_var)
    return load_api(
        send,
        kind=kind,
        project_id=opts.project,
        environment=opts.environment or DEFAULT_ENVIRONMENT,
        service=opts.service,
        token_var=token_var,
    )


def _flag_list(flags: list[str]) -> str:
    return flags[0] if len(flags) == 1 else f"{', '.join(flags[:-1])} and {flags[-1]}"


def _find_token(environ: Mapping[str, str]) -> tuple[str | None, str, TokenKind]:
    for var, kind in TOKEN_VARS:
        value = environ.get(var, "").strip()
        if value:
            return value, var, kind
    return None, "", "project"


def _refuse_existing(path: Path, force: bool) -> None:
    if path.exists() and not force:
        raise CommandError(
            "file_exists",
            f"{path} already exists; use --force to overwrite it",
            exit_code=EXIT_USAGE,
        )


def _write(project: Project, path: Path, force: bool) -> None:
    """Write through a temporary file, so a file that fails validation is never left behind."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(dump_project(project), encoding="utf-8")
        problems = validate_file(tmp)
        if problems:
            raise CommandError(
                "unexpected_error",
                "the imported project did not pass validation",
                [p.to_dict() for p in problems],
            )
        _refuse_existing(path, force)  # it may have appeared while Railway was being read
        os.replace(tmp, path)
    except OSError as e:
        raise CommandError(
            "file_unreadable", f"cannot write {path}: {e.strerror or e}", exit_code=EXIT_USAGE
        ) from None
    finally:
        tmp.unlink(missing_ok=True)


def _scrubbed(exc: CommandError, token: str | None) -> CommandError:
    """Belt and braces: the token must not reach any error text."""
    if not token:
        return exc

    def clean(text: str) -> str:
        return text.replace(token, "[redacted]")

    return CommandError(
        exc.code,
        clean(exc.message),
        [{k: clean(v) for k, v in d.items()} for d in exc.details],
        exit_code=exc.exit_code,
    )
