from __future__ import annotations

import json
import os
import traceback
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any

import typer

from ownyard.engine_api import (
    DownResult,
    EngineError,
    LogLine,
    PlanResult,
    StatusResult,
    UpResult,
    account_line,
)
from ownyard.project import Project, ProjectError

EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_USAGE = 2
EXIT_AWS = 3
EXIT_DECLINED = 4

# Engine error codes that are not AWS or deploy failures.
_ENGINE_EXIT_OVERRIDES = {"not_implemented": EXIT_UNEXPECTED}


class CommandError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        details: Sequence[str | dict[str, str]] = (),
        exit_code: int = EXIT_UNEXPECTED,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        # The one place that gives details their JSON shape: objects with a message.
        self.details: list[dict[str, str]] = [
            {"message": d} if isinstance(d, str) else d for d in details
        ]
        self.exit_code = exit_code


@dataclass(frozen=True)
class Reply:
    data: dict[str, Any]
    human: str


def error_from(exc: BaseException) -> CommandError:
    if isinstance(exc, CommandError):
        return exc
    if isinstance(exc, ProjectError):
        return CommandError(
            exc.code, str(exc), [p.to_dict() for p in exc.problems], exit_code=EXIT_USAGE
        )
    if isinstance(exc, EngineError):
        exit_code = _ENGINE_EXIT_OVERRIDES.get(exc.code, EXIT_AWS)
        return CommandError(exc.code, exc.message, exc.details, exit_code=exit_code)
    return CommandError("unexpected_error", f"{type(exc).__name__}: {exc}")


def success_envelope(command: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "command": command, "data": data}


def error_envelope(command: str, err: CommandError) -> dict[str, Any]:
    error = {"code": err.code, "message": err.message, "details": err.details}
    return {"ok": False, "command": command, "error": error}


class Output:
    """Everything a command writes goes through here, so JSON mode cannot leak prose."""

    def __init__(self, command: str, json_mode: bool) -> None:
        self.command = command
        self.json_mode = json_mode

    def say(self, text: str) -> None:
        if not self.json_mode:
            typer.echo(text)

    def progress(self, message: str) -> None:
        typer.echo(message, err=True)

    def success(self, reply: Reply) -> None:
        if self.json_mode:
            typer.echo(json.dumps(success_envelope(self.command, reply.data), indent=2))
        else:
            typer.echo(reply.human)

    def fail(self, exc: BaseException) -> int:
        err = error_from(exc)
        if err.code == "unexpected_error" and os.environ.get("OWNYARD_DEBUG") == "1":
            typer.echo("".join(traceback.format_exception(exc)), err=True)
        if self.json_mode:
            typer.echo(json.dumps(error_envelope(self.command, err), indent=2))
        else:
            typer.echo(f"error: {err.message}", err=True)
            for detail in err.details:
                typer.echo(f"  - {_detail_text(detail)}", err=True)
        return err.exit_code

    def confirm(self, prompt: str, summary: Sequence[str]) -> None:
        """Ask the user to go ahead; never prompts in JSON mode."""
        if self.json_mode:
            raise CommandError(
                "confirmation_required",
                f"{prompt} Re-run with --yes to proceed.",
                summary,
                exit_code=EXIT_DECLINED,
            )
        try:
            ok = typer.confirm(prompt, default=False)
        except typer.Abort:
            ok = False
        if not ok:
            raise CommandError(
                "declined", "Cancelled, nothing was changed.", exit_code=EXIT_DECLINED
            )


def _detail_text(detail: dict[str, str]) -> str:
    path = detail.get("path")
    return f"{path}: {detail['message']}" if path else detail["message"]


def _usd(amount: float) -> str:
    return f"${amount:,.2f}"


def _account(account_id: str, identity: str) -> str:
    return f"Account:  {account_id} ({identity})"


def plan_summary(plan: PlanResult, region: str) -> list[str]:
    return [
        account_line(plan.account_id, plan.identity, region),
        f"{plan.creates} to create, {plan.updates} to update, {plan.deletes} to delete",
        f"estimated cost {_usd(plan.monthly_cost.total_usd)} per month",
    ]


def down_summary(
    project: Project, *, delete_database: bool, final_snapshot: bool, account_id: str
) -> tuple[str, str]:
    """The confirmation prompt and the one-line consequence for the database."""
    if not project.database:
        effect = "This project has no database."
    elif not delete_database:
        effect = (
            "The database is NOT removed: it keeps running and keeps costing money. "
            "To delete it as well, run: ownyard down --delete-database"
        )
    elif final_snapshot:
        effect = "The database will be DELETED after a final snapshot."
    else:
        effect = "The database will be DELETED with NO final snapshot."
    prompt = (
        f"Remove everything ownyard deployed for '{project.name}' in {project.region} "
        f"(AWS account {account_id})?"
    )
    return prompt, effect


def render_plan(plan: PlanResult, region: str) -> str:
    lines = [
        account_line(plan.account_id, plan.identity, region),
        f"Plan: {plan.creates} to create, {plan.updates} to update, {plan.deletes} to delete",
    ]
    lines.extend(f"  {r}" for r in plan.resources)
    lines.append("")
    lines.append("Estimated monthly cost:")
    items = plan.monthly_cost.items
    width = max((len(i.name) for i in items), default=0)
    for item in items:
        note = f"  {item.note}" if item.note else ""
        lines.append(f"  {item.name:<{width}}  {_usd(item.monthly_usd):>10}{note}")
    lines.append(f"  {'Total':<{width}}  {_usd(plan.monthly_cost.total_usd):>10}")
    return "\n".join(lines)


def render_up(result: UpResult) -> str:
    lines = [
        f"Deployed in {result.duration_seconds:.1f}s",
        f"  URL:      {result.url}",
        f"  Image:    {result.image}",
        f"  Service:  {result.service_arn}",
        f"  {_account(result.account_id, result.identity)}",
    ]
    if result.database_endpoint:
        lines.append(f"  Database: {result.database_endpoint}")
    return "\n".join(lines)


def render_down(result: DownResult) -> str:
    lines = [f"Removed {result.removed} resource{'' if result.removed == 1 else 's'}."]
    if result.snapshot_id:
        lines.append(f"Database snapshot: {result.snapshot_id}")
    if result.kept:
        lines.append("Kept (still running or stored, and still billed):")
        lines.extend(f"  {k}" for k in result.kept)
    lines.append(_account(result.account_id, result.identity))
    return "\n".join(lines)


def render_status(result: StatusResult) -> str:
    account = _account(result.account_id, result.identity)
    if not result.deployed:
        return f"Not deployed.\n{account}"
    lines = [
        f"URL:      {result.url or '-'}",
        f"Tasks:    {result.running} running, {result.desired} desired",
    ]
    if result.database_status is not None:
        lines.append(f"Database: {result.database_status}")
    lines.append(account)
    return "\n".join(lines)


def render_log_line(line: LogLine) -> str:
    return f"{line.timestamp.isoformat()} {line.stream} {line.message}"


def render_eject(path: str, files: Sequence[str]) -> str:
    lines = [f"Wrote {len(files)} files to {path}:"]
    lines.extend(f"  {name}" for name in files)
    lines.append("")
    lines.append(f"Next: follow {PurePath(path) / 'README.md'} to take over the existing stack.")
    lines.append("After that, do not run ownyard up or ownyard down for this project.")
    return "\n".join(lines)


def render_import(data: dict[str, Any]) -> str:
    lines = [f"Wrote {data['path']} (read from {data['source']})"]
    sections: list[tuple[str, list[str]]] = [
        ("Imported:", list(data["imported"])),
        ("Not imported:", [f"{n['what']}: {n['why']}" for n in data["not_imported"]]),
        ("To do:", list(data["needs_action"])),
        (
            "Create the secrets (replace the placeholder value in each):",
            list(data["secret_commands"]),
        ),
        ("Notes:", list(data["notes"])),
    ]
    for title, items in sections:
        if items:
            lines.append("")
            lines.append(title)
            lines.extend(f"  - {item}" for item in items)
    return "\n".join(lines)
