import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Annotated

import typer

from ownyard.engine_api import Engine, account_line
from ownyard.output import (
    EXIT_USAGE,
    CommandError,
    Output,
    Reply,
    down_summary,
    plan_summary,
    render_down,
    render_log_line,
    render_plan,
    render_status,
    render_up,
)
from ownyard.project import default_name, load_project, starter_toml

DEFAULT_FILE = Path("ownyard.toml")
_SINCE_RE = re.compile(r"^(\d+)([smhd])$")
_SINCE_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}

app = typer.Typer(
    name="ownyard",
    help="Railway's workflow on your own AWS account.",
    add_completion=False,
    no_args_is_help=True,
)
import_app = typer.Typer(help="Build a ownyard.toml from another platform.", no_args_is_help=True)
app.add_typer(import_app, name="import")

FileOption = Annotated[
    Path | None,
    typer.Option("--file", help="Path to the project file. Default: ./ownyard.toml"),
]
JsonOption = Annotated[
    bool,
    typer.Option("--json", help="Print one JSON object on stdout; progress goes to stderr."),
]
YesOption = Annotated[bool, typer.Option("--yes", help="Do not ask for confirmation.")]


@dataclass
class _Globals:
    file: Path | None
    json_mode: bool


def get_engine() -> Engine:
    # Imported here so validate and init never load boto3 or pulumi.
    from ownyard.engine import AwsEngine

    return AwsEngine()


@app.callback()
def _root(ctx: typer.Context, file: FileOption = None, json_output: JsonOption = False) -> None:
    ctx.obj = _Globals(file, json_output)


def _run(
    ctx: typer.Context,
    command: str,
    file: Path | None,
    json_output: bool,
    body: Callable[[Output, Path], Reply | None],
) -> None:
    # --file and --json work before or after the command name.
    root = ctx.obj if isinstance(ctx.obj, _Globals) else _Globals(None, False)
    path = file or root.file or DEFAULT_FILE
    out = Output(command, json_output or root.json_mode)
    try:
        reply = body(out, path)
    except Exception as exc:
        raise typer.Exit(out.fail(exc)) from None
    if reply is not None:
        out.success(reply)


def _usage(message: str) -> CommandError:
    return CommandError("invalid_usage", message, exit_code=EXIT_USAGE)


def _parse_since(text: str) -> timedelta:
    m = _SINCE_RE.match(text)
    if not m or int(m.group(1)) == 0:
        raise _usage(f"--since must look like 30s, 10m, 2h or 1d, got {text!r}")
    return timedelta(**{_SINCE_UNITS[m.group(2)]: int(m.group(1))})


@app.command()
def init(
    ctx: typer.Context,
    name: Annotated[str | None, typer.Option("--name", help="Project name.")] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing file.")] = False,
    file: FileOption = None,
    json_output: JsonOption = False,
) -> None:
    """Write a starter ownyard.toml."""

    def body(out: Output, path: Path) -> Reply:
        if path.exists() and not force:
            raise CommandError(
                "file_exists",
                f"{path} already exists; use --force to overwrite it",
                exit_code=EXIT_USAGE,
            )
        project_name = name or default_name(path.resolve().parent.name)
        path.write_text(starter_toml(project_name), encoding="utf-8")
        return Reply({"path": str(path), "name": project_name}, f"Wrote {path}")

    _run(ctx, "init", file, json_output, body)


@app.command()
def validate(ctx: typer.Context, file: FileOption = None, json_output: JsonOption = False) -> None:
    """Load and validate the project file."""

    def body(out: Output, path: Path) -> Reply:
        project = load_project(path)
        data = {"valid": True, "path": str(path), "name": project.name, "region": project.region}
        return Reply(data, f"{path} is valid")

    _run(ctx, "validate", file, json_output, body)


@app.command()
def plan(ctx: typer.Context, file: FileOption = None, json_output: JsonOption = False) -> None:
    """Show what up would change and what it would cost. Changes nothing."""

    def body(out: Output, path: Path) -> Reply:
        project = load_project(path)
        result = get_engine().plan(project, path.resolve().parent)
        return Reply(result.to_dict(), render_plan(result, project.region))

    _run(ctx, "plan", file, json_output, body)


@app.command()
def up(
    ctx: typer.Context,
    yes: YesOption = False,
    file: FileOption = None,
    json_output: JsonOption = False,
) -> None:
    """Show the plan and cost, then build and deploy."""

    def body(out: Output, path: Path) -> Reply:
        project = load_project(path)
        engine = get_engine()
        project_dir = path.resolve().parent
        plan = engine.plan(project, project_dir)
        out.say(render_plan(plan, project.region))
        if not yes:
            out.confirm("Deploy this?", plan_summary(plan, project.region))
        result = engine.up(project, project_dir, out.progress)
        return Reply({**result.to_dict(), "plan": plan.to_dict()}, render_up(result))

    _run(ctx, "up", file, json_output, body)


@app.command()
def down(
    ctx: typer.Context,
    yes: YesOption = False,
    delete_database: Annotated[
        bool, typer.Option("--delete-database", help="Also delete the database.")
    ] = False,
    no_final_snapshot: Annotated[
        bool,
        typer.Option(
            "--no-final-snapshot", help="With --delete-database, skip the final snapshot."
        ),
    ] = False,
    file: FileOption = None,
    json_output: JsonOption = False,
) -> None:
    """Remove the service. The database keeps costing money unless --delete-database."""

    def body(out: Output, path: Path) -> Reply:
        if no_final_snapshot and not delete_database:
            raise _usage("--no-final-snapshot only makes sense together with --delete-database")
        project = load_project(path)
        engine = get_engine()
        final_snapshot = not no_final_snapshot
        if not yes:
            account_id, identity = engine.whoami(project)
            prompt, effect = down_summary(
                project,
                delete_database=delete_database,
                final_snapshot=final_snapshot,
                account_id=account_id,
            )
            who = account_line(account_id, identity, project.region)
            out.say(who)
            out.say(effect)
            out.confirm(prompt, [who, effect])
        result = engine.down(
            project,
            delete_database=delete_database,
            final_snapshot=final_snapshot,
            on_event=out.progress,
        )
        human = render_down(result)
        if project.database and not delete_database:
            human += "\nThe database is still running and still costing money."
            human += "\nTo delete it as well: ownyard down --delete-database"
        return Reply(result.to_dict(), human)

    _run(ctx, "down", file, json_output, body)


@app.command()
def status(ctx: typer.Context, file: FileOption = None, json_output: JsonOption = False) -> None:
    """Show the service URL, task counts and database status."""

    def body(out: Output, path: Path) -> Reply:
        project = load_project(path)
        result = get_engine().status(project)
        return Reply(result.to_dict(), render_status(result))

    _run(ctx, "status", file, json_output, body)


@app.command()
def logs(
    ctx: typer.Context,
    follow: Annotated[bool, typer.Option("--follow", help="Keep streaming new lines.")] = False,
    since: Annotated[
        str, typer.Option("--since", help="How far back to read: 30s, 10m, 2h, 1d.")
    ] = "10m",
    file: FileOption = None,
    json_output: JsonOption = False,
) -> None:
    """Show service logs."""

    def body(out: Output, path: Path) -> Reply | None:
        if follow and out.json_mode:
            raise _usage("--follow cannot be combined with --json: the output must be one object")
        window = _parse_since(since)
        project = load_project(path)
        lines = get_engine().logs(project, follow=follow, since=window)
        if out.json_mode:
            return Reply({"lines": [line.to_dict() for line in lines]}, "")
        try:
            for line in lines:
                out.say(render_log_line(line))
        except KeyboardInterrupt:
            pass
        return None

    _run(ctx, "logs", file, json_output, body)


@import_app.command("railway")
def import_railway(
    ctx: typer.Context,
    project: Annotated[
        str | None,
        typer.Option("--project", help="Railway project id. Required with RAILWAY_API_TOKEN."),
    ] = None,
    environment: Annotated[
        str | None, typer.Option("--environment", help="Railway environment. Default: production.")
    ] = None,
    service: Annotated[
        str | None, typer.Option("--service", help="Railway service to import as the web service.")
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", help="Read this railway.json or railway.toml, not the API."),
    ] = None,
    out_path: Annotated[
        Path | None,
        typer.Option("--out", help="Where to write the project file. Default: --file."),
    ] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing file.")] = False,
    name: Annotated[str | None, typer.Option("--name", help="Name of the ownyard project.")] = None,
    region: Annotated[str, typer.Option("--region", help="AWS region.")] = "us-east-1",
    plain: Annotated[
        list[str] | None,
        typer.Option("--plain", help="Copy this variable's value into env. Repeatable."),
    ] = None,
    file: FileOption = None,
    json_output: JsonOption = False,
) -> None:
    """Build an ownyard.toml from a Railway project (RAILWAY_TOKEN or RAILWAY_API_TOKEN)."""

    def body(out: Output, path: Path) -> Reply:
        # Imported here so the other commands never load the importer.
        import os

        from ownyard.importers.railway import ImportOptions, run_import
        from ownyard.output import render_import

        options = ImportOptions(
            out=out_path or path,
            force=force,
            name=name,
            region=region,
            plain=tuple(plain or ()),
            project=project,
            environment=environment,
            service=service,
            config=config,
        )
        data = run_import(options, os.environ).to_dict()
        return Reply(data, render_import(data))

    _run(ctx, "import railway", file, json_output, body)


@app.command()
def eject(
    ctx: typer.Context,
    out_dir: Annotated[
        Path, typer.Option("--out", help="Directory for the Pulumi program.")
    ] = Path("infra"),
    force: Annotated[
        bool,
        typer.Option("--force", help="Write into a non-empty directory; deletes nothing."),
    ] = False,
    file: FileOption = None,
    json_output: JsonOption = False,
) -> None:
    """Write a standalone Pulumi project that deploys the same resources without ownyard."""

    def body(out: Output, path: Path) -> Reply:
        # Imported here so the other commands never load pulumi.
        from ownyard.eject import eject_project
        from ownyard.output import render_eject

        result = eject_project(path, out_dir, force=force)
        return Reply(result.to_dict(), render_eject(result.path, result.files))

    _run(ctx, "eject", file, json_output, body)
