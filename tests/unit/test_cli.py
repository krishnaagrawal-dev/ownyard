import json
import subprocess
import sys
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import tomli_w
from typer.testing import CliRunner, Result

from fakes import ACCOUNT, DOWN, IDENTITY, LOGS, PLAN, STATUS, UP, FakeEngine
from ownyard import cli, output
from ownyard.engine_api import EngineError

runner = CliRunner()

VALID = {
    "name": "myapp",
    "region": "us-east-1",
    "service": {"web": {"port": 8000}},
    "database": {"main": {}},
}


@pytest.fixture
def toml_path(tmp_path: Path) -> Path:
    path = tmp_path / "ownyard.toml"
    path.write_text(tomli_w.dumps(VALID), encoding="utf-8")
    return path


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    fake = FakeEngine()
    monkeypatch.setattr(cli, "get_engine", lambda: fake)
    return fake


def run(*args: str, input: str | None = None) -> Result:
    result = runner.invoke(cli.app, list(args), input=input)
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    return result


def envelope(result: Result) -> dict[str, Any]:
    """stdout must be exactly one JSON object."""
    parsed = json.loads(result.stdout)
    assert isinstance(parsed, dict)
    return parsed


def assert_success(result: Result, command: str) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    env = envelope(result)
    assert set(env) == {"ok", "command", "data"}
    assert env["ok"] is True
    assert env["command"] == command
    assert isinstance(env["data"], dict)
    data: dict[str, Any] = env["data"]
    return data


def assert_failure(result: Result, command: str, code: str, exit_code: int) -> dict[str, Any]:
    assert result.exit_code == exit_code, result.output
    env = envelope(result)
    assert set(env) == {"ok", "command", "error"}
    assert env["ok"] is False
    assert env["command"] == command
    assert set(env["error"]) == {"code", "message", "details"}
    assert env["error"]["code"] == code
    assert isinstance(env["error"]["message"], str)
    assert isinstance(env["error"]["details"], list)
    error: dict[str, Any] = env["error"]
    return error


# init


def test_init_writes_a_valid_file(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    result = run("--file", str(path), "init", "--name", "demo")
    assert result.exit_code == 0
    assert result.stdout == f"Wrote {path}\n"
    assert run("--file", str(path), "validate").exit_code == 0


def test_init_json(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    result = run("--json", "--file", str(path), "init", "--name", "demo")
    assert assert_success(result, "init") == {"path": str(path), "name": "demo"}


def test_init_names_the_project_after_the_directory(tmp_path: Path) -> None:
    project_dir = tmp_path / "Cool_Shop"
    project_dir.mkdir()
    result = run("--json", "--file", str(project_dir / "ownyard.toml"), "init")
    assert assert_success(result, "init")["name"] == "cool-shop"


def test_init_refuses_to_overwrite(toml_path: Path) -> None:
    before = toml_path.read_text(encoding="utf-8")
    result = run("--file", str(toml_path), "init")
    assert result.exit_code == 2
    assert "already exists" in result.stderr
    assert result.stdout == ""
    assert toml_path.read_text(encoding="utf-8") == before


def test_init_refuses_to_overwrite_json(toml_path: Path) -> None:
    result = run("--json", "--file", str(toml_path), "init")
    assert_failure(result, "init", "file_exists", 2)


def test_init_force_overwrites(toml_path: Path) -> None:
    result = run("--file", str(toml_path), "init", "--force", "--name", "fresh")
    assert result.exit_code == 0
    assert 'name = "fresh"' in toml_path.read_text(encoding="utf-8")


def test_init_rejects_a_bad_name(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    result = run("--json", "--file", str(path), "init", "--name", "Bad Name")
    error = assert_failure(result, "init", "invalid_project", 2)
    assert error["details"][0]["path"] == "name"
    assert not path.exists()


# validate


def test_validate_ok(toml_path: Path) -> None:
    result = run("--file", str(toml_path), "validate")
    assert result.exit_code == 0
    assert result.stdout == f"{toml_path} is valid\n"


def test_validate_ok_json(toml_path: Path) -> None:
    result = run("--json", "--file", str(toml_path), "validate")
    assert assert_success(result, "validate") == {
        "valid": True,
        "path": str(toml_path),
        "name": "myapp",
        "region": "us-east-1",
    }


def write_invalid(path: Path) -> None:
    path.write_text(
        tomli_w.dumps(
            {"name": "X", "region": "us-east-1", "service": {"web": {"port": 0, "nope": 1}}}
        ),
        encoding="utf-8",
    )


def test_validate_reports_every_problem(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    write_invalid(path)
    result = run("--file", str(path), "validate")
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "  - name: must match" in result.stderr
    assert "  - service.web.port: " in result.stderr
    assert "  - service.web.nope: unknown key" in result.stderr


def test_validate_failure_json(tmp_path: Path) -> None:
    path = tmp_path / "ownyard.toml"
    write_invalid(path)
    result = run("--file", str(path), "validate", "--json")
    error = assert_failure(result, "validate", "invalid_project", 2)
    assert error["message"] == "3 problems found in the project file"
    assert [d["path"] for d in error["details"]] == ["name", "service.web.port", "service.web.nope"]
    assert all(set(d) == {"path", "message"} for d in error["details"])


def test_validate_missing_file(tmp_path: Path) -> None:
    result = run("--json", "--file", str(tmp_path / "nope.toml"), "validate")
    assert_failure(result, "validate", "file_not_found", 2)


def test_default_file_is_ownyard_toml_in_the_working_directory(
    tmp_path: Path, toml_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert assert_success(run("--json", "validate"), "validate")["path"] == "ownyard.toml"


# plan


def test_plan_human_changes_nothing_and_never_asks(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "plan", input="")
    assert result.exit_code == 0, result.output
    assert result.stdout == output.render_plan(PLAN, "us-east-1") + "\n"
    assert result.stdout.startswith(WHO)
    assert result.stderr == ""
    assert engine.names() == ["plan"]
    assert engine.kwargs("plan")["project_dir"] == toml_path.resolve().parent


WHO = f"AWS account {ACCOUNT} as {IDENTITY}, region us-east-1"


def test_plan_json(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "plan", "--json")
    assert assert_success(result, "plan") == PLAN.to_dict()
    assert engine.names() == ["plan"]


def test_plan_invalid_project_never_reaches_the_engine(tmp_path: Path, engine: FakeEngine) -> None:
    path = tmp_path / "ownyard.toml"
    write_invalid(path)
    assert_failure(run("--json", "--file", str(path), "plan"), "plan", "invalid_project", 2)
    assert engine.calls == []


def test_plan_engine_error(toml_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeEngine(raises={"plan": EngineError("no_default_vpc", "no default VPC", ["fix it"])})
    monkeypatch.setattr(cli, "get_engine", lambda: fake)
    error = assert_failure(
        run("--json", "--file", str(toml_path), "plan"), "plan", "no_default_vpc", 3
    )
    assert error["details"] == [{"message": "fix it"}]


def test_real_engine_factory_returns_the_aws_engine() -> None:
    from ownyard.engine import AwsEngine

    assert isinstance(cli.get_engine(), AwsEngine)


# up


def test_up_yes_human(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "up", "--yes")
    assert result.exit_code == 0, result.output
    assert "Plan: 7 to create, 1 to update, 0 to delete" in result.stdout
    assert "Total" in result.stdout
    assert "URL:      https://myapp.example.com" in result.stdout
    assert "Deploy this?" not in result.output
    assert result.stderr == "building image\ndeploying\n"
    assert engine.names() == ["plan", "up"]
    assert engine.kwargs("up")["project_dir"] == toml_path.resolve().parent
    assert engine.kwargs("plan")["project"].name == "myapp"


def test_up_yes_json(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "up", "--yes", "--json")
    assert assert_success(result, "up") == {**UP.to_dict(), "plan": PLAN.to_dict()}
    assert result.stderr == "building image\ndeploying\n"


def test_up_human_confirmed(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "up", input="y\n")
    assert result.exit_code == 0, result.output
    assert "Deploy this?" in result.stdout
    assert engine.names() == ["plan", "up"]


def test_up_human_declined(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "up", input="n\n")
    assert result.exit_code == 4
    assert "Cancelled" in result.stderr
    assert engine.names() == ["plan"]


def test_up_human_without_a_terminal_counts_as_declined(
    toml_path: Path, engine: FakeEngine
) -> None:
    result = run("--file", str(toml_path), "up", input="")
    assert result.exit_code == 4
    assert engine.names() == ["plan"]


def test_up_json_without_yes_requires_confirmation_and_never_prompts(
    toml_path: Path, engine: FakeEngine
) -> None:
    result = run("--file", str(toml_path), "--json", "up", input="y\n")
    error = assert_failure(result, "up", "confirmation_required", 4)
    assert "--yes" in error["message"]
    assert error["details"] == [
        {"message": WHO},
        {"message": "7 to create, 1 to update, 0 to delete"},
        {"message": "estimated cost $21.42 per month"},
    ]
    assert engine.names() == ["plan"]


def test_up_engine_error_json(toml_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeEngine(
        raises={"up": EngineError("missing_secret_values", "no values", ["STRIPE_KEY"])}
    )
    monkeypatch.setattr(cli, "get_engine", lambda: fake)
    result = run("--file", str(toml_path), "up", "--yes", "--json")
    error = assert_failure(result, "up", "missing_secret_values", 3)
    assert error["details"] == [{"message": "STRIPE_KEY"}]
    assert error["message"] == "no values"


def test_up_engine_error_human(toml_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeEngine(raises={"plan": EngineError("no_default_vpc", "no default VPC", ["fix it"])})
    monkeypatch.setattr(cli, "get_engine", lambda: fake)
    result = run("--file", str(toml_path), "up", "--yes")
    assert result.exit_code == 3
    assert result.stdout == ""
    assert result.stderr == "error: no default VPC\n  - fix it\n"


def test_up_invalid_project_never_reaches_the_engine(tmp_path: Path, engine: FakeEngine) -> None:
    path = tmp_path / "ownyard.toml"
    write_invalid(path)
    result = run("--file", str(path), "up", "--yes", "--json")
    assert_failure(result, "up", "invalid_project", 2)
    assert engine.calls == []


def test_unexpected_exception_is_exit_1(toml_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeEngine(raises={"status": RuntimeError("kaput")})
    monkeypatch.setattr(cli, "get_engine", lambda: fake)
    error = assert_failure(
        run("--json", "--file", str(toml_path), "status"), "status", "unexpected_error", 1
    )
    assert error["message"] == "RuntimeError: kaput"


def test_validate_and_init_do_not_import_boto3_or_pulumi(tmp_path: Path) -> None:
    script = (
        "import sys\n"
        "from typer.testing import CliRunner\n"
        "from ownyard.cli import app\n"
        "r = CliRunner()\n"
        "assert r.invoke(app, ['init', '--file', sys.argv[1]]).exit_code == 0\n"
        "assert r.invoke(app, ['validate', '--file', sys.argv[1]]).exit_code == 0\n"
        "loaded = [m for m in ('boto3', 'pulumi', 'pulumi_aws') if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "ownyard.toml")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


# down


def test_down_default_keeps_the_database(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "down", "--yes")
    assert result.exit_code == 0, result.output
    assert engine.kwargs("down")["delete_database"] is False
    assert engine.kwargs("down")["final_snapshot"] is True
    assert "Removed 9 resources." in result.stdout
    assert "Database snapshot: myapp-final-1" in result.stdout
    assert result.stderr == "removing resources\n"


def test_down_delete_database_takes_a_final_snapshot(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "down", "--yes", "--delete-database")
    assert result.exit_code == 0
    kwargs = engine.kwargs("down")
    assert (kwargs["delete_database"], kwargs["final_snapshot"]) == (True, True)


def test_down_delete_database_without_snapshot(toml_path: Path, engine: FakeEngine) -> None:
    result = run(
        "--file", str(toml_path), "down", "--yes", "--delete-database", "--no-final-snapshot"
    )
    assert result.exit_code == 0
    kwargs = engine.kwargs("down")
    assert (kwargs["delete_database"], kwargs["final_snapshot"]) == (True, False)


def test_down_no_final_snapshot_alone_is_a_usage_error(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "down", "--yes", "--no-final-snapshot")
    assert result.exit_code == 2
    assert "--delete-database" in result.stderr
    assert engine.calls == []


def test_down_no_final_snapshot_alone_is_a_usage_error_json(
    toml_path: Path, engine: FakeEngine
) -> None:
    result = run("--file", str(toml_path), "down", "--no-final-snapshot", "--json")
    assert_failure(result, "down", "invalid_usage", 2)
    assert engine.calls == []


def test_down_json(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "down", "--yes", "--json")
    assert assert_success(result, "down") == DOWN.to_dict()


def test_down_json_without_yes_requires_confirmation(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "down", "--delete-database", "--json", input="y\n")
    error = assert_failure(result, "down", "confirmation_required", 4)
    assert error["details"] == [
        {"message": WHO},
        {"message": "The database will be DELETED after a final snapshot."},
    ]
    assert error["message"].startswith(
        f"Remove everything ownyard deployed for 'myapp' in us-east-1 (AWS account {ACCOUNT})?"
    )
    assert engine.names() == ["whoami"]  # nothing was removed


def test_down_human_confirmation_states_the_consequence(
    toml_path: Path, engine: FakeEngine
) -> None:
    declined = run(
        "--file", str(toml_path), "down", "--delete-database", "--no-final-snapshot", input="n\n"
    )
    assert declined.exit_code == 4
    assert "NO final snapshot" in declined.stdout
    assert WHO in declined.stdout
    assert (
        f"Remove everything ownyard deployed for 'myapp' in us-east-1 (AWS account {ACCOUNT})?"
        in declined.stdout
    )
    assert engine.names() == ["whoami"]

    confirmed = run("--file", str(toml_path), "down", input="y\n")
    assert confirmed.exit_code == 0
    assert "NOT removed" in confirmed.stdout
    assert "keeps costing money" in confirmed.stdout
    assert engine.names() == ["whoami", "whoami", "down"]


def test_down_without_delete_database_warns_that_it_keeps_costing_money(
    toml_path: Path, engine: FakeEngine
) -> None:
    result = run("--file", str(toml_path), "down", "--yes")
    assert "The database is still running and still costing money." in result.stdout
    assert "ownyard down --delete-database" in result.stdout
    assert "snapshot of it" not in result.output


def test_down_json_data_has_no_warning_prose(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "down", "--yes", "--json")
    assert "still costing money" not in result.stdout


def test_down_delete_database_has_no_keeps_costing_hint(
    toml_path: Path, engine: FakeEngine
) -> None:
    result = run("--file", str(toml_path), "down", "--yes", "--delete-database")
    assert "still costing money" not in result.stdout


def test_down_without_a_database_has_no_hint(tmp_path: Path, engine: FakeEngine) -> None:
    path = tmp_path / "ownyard.toml"
    path.write_text(tomli_w.dumps({k: v for k, v in VALID.items() if k != "database"}))
    result = run("--file", str(path), "down", "--yes")
    assert result.exit_code == 0
    assert "still costing money" not in result.stdout


def test_down_help_does_not_promise_a_snapshot() -> None:
    text = " ".join(run("down", "--help").stdout.split())
    assert "costing money" in text
    assert "snapshot of it" not in text


def test_debug_env_adds_a_traceback_on_stderr_only(
    toml_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeEngine(raises={"status": RuntimeError("kaput")})
    monkeypatch.setattr(cli, "get_engine", lambda: fake)
    monkeypatch.setenv("OWNYARD_DEBUG", "1")
    result = run("--json", "--file", str(toml_path), "status")
    assert_failure(result, "status", "unexpected_error", 1)
    assert "Traceback" in result.stderr
    assert "Traceback" not in result.stdout


# status


def test_status_human(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "status")
    assert result.exit_code == 0
    assert result.stdout == (
        "URL:      https://myapp.example.com\nTasks:    2 running, 2 desired\n"
        f"Database: available\nAccount:  {ACCOUNT} ({IDENTITY})\n"
    )
    assert engine.names() == ["status"]


def test_status_json(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "status", "--json")
    assert assert_success(result, "status") == STATUS.to_dict()


def test_status_not_deployed(toml_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ownyard.engine_api import StatusResult

    empty = StatusResult(False, None, 0, 0, None, ACCOUNT, IDENTITY)
    monkeypatch.setattr(cli, "get_engine", lambda: FakeEngine(status=empty))
    shown = run("--file", str(toml_path), "status").stdout
    assert shown == f"Not deployed.\nAccount:  {ACCOUNT} ({IDENTITY})\n"
    data = assert_success(run("--json", "--file", str(toml_path), "status"), "status")
    assert data == {
        "deployed": False,
        "url": None,
        "running": 0,
        "desired": 0,
        "database_status": None,
        "account_id": ACCOUNT,
        "identity": IDENTITY,
    }


# logs


def test_logs_human(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "logs")
    assert result.exit_code == 0
    assert result.stdout == (
        "2026-12-22T10:00:00+00:00 stdout listening on 8000\n"
        "2026-12-22T10:00:05+00:00 stderr slow query\n"
    )
    kwargs = engine.kwargs("logs")
    assert (kwargs["follow"], kwargs["since"]) == (False, timedelta(minutes=10))


def test_logs_json(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--file", str(toml_path), "logs", "--json")
    assert assert_success(result, "logs") == {"lines": [line.to_dict() for line in LOGS]}


def test_logs_empty_json(toml_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "get_engine", lambda: FakeEngine(logs=[]))
    assert assert_success(run("--json", "--file", str(toml_path), "logs"), "logs") == {"lines": []}


@pytest.mark.parametrize(
    ("since", "expected"),
    [
        ("30s", timedelta(seconds=30)),
        ("10m", timedelta(minutes=10)),
        ("2h", timedelta(hours=2)),
        ("1d", timedelta(days=1)),
    ],
)
def test_logs_since(toml_path: Path, engine: FakeEngine, since: str, expected: timedelta) -> None:
    assert run("--file", str(toml_path), "logs", "--since", since).exit_code == 0
    assert engine.kwargs("logs")["since"] == expected


@pytest.mark.parametrize("since", ["10", "m", "0m", "-5m", "1w", "ten minutes"])
def test_logs_rejects_a_bad_since(toml_path: Path, engine: FakeEngine, since: str) -> None:
    result = run("--json", "--file", str(toml_path), "logs", "--since", since)
    assert_failure(result, "logs", "invalid_usage", 2)
    assert engine.calls == []


def test_logs_follow_human_streams_lines(toml_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeEngine()
    monkeypatch.setattr(cli, "get_engine", lambda: fake)
    result = run("--file", str(toml_path), "logs", "--follow")
    assert result.exit_code == 0
    assert fake.kwargs("logs")["follow"] is True


def test_logs_follow_stops_quietly_on_ctrl_c(
    toml_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Interrupted(FakeEngine):
        def logs(self, project: Any, *, follow: bool, since: timedelta) -> Iterator[Any]:
            yield LOGS[0]
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "get_engine", lambda: Interrupted())
    result = run("--file", str(toml_path), "logs", "--follow")
    assert result.exit_code == 0
    assert result.stdout.count("\n") == 1


def test_logs_follow_with_json_is_a_usage_error(toml_path: Path, engine: FakeEngine) -> None:
    result = run("--json", "--file", str(toml_path), "logs", "--follow")
    error = assert_failure(result, "logs", "invalid_usage", 2)
    assert "--follow" in error["message"]
    assert engine.calls == []


# global options and JSON hygiene


def test_json_and_file_work_before_or_after_the_command(toml_path: Path) -> None:
    before = run("--json", "--file", str(toml_path), "validate")
    after = run("validate", "--json", "--file", str(toml_path))
    assert assert_success(before, "validate") == assert_success(after, "validate")


def test_json_stdout_is_one_object_even_when_progress_is_printed(
    toml_path: Path, engine: FakeEngine
) -> None:
    result = run("--json", "--file", str(toml_path), "up", "--yes")
    assert result.stdout.count("\n{") == 0
    assert result.stdout.startswith("{") and result.stdout.rstrip().endswith("}")
    assert json.loads(result.stdout)["ok"] is True
    assert "building image" in result.stderr
    assert "building image" not in result.stdout


def test_no_command_shows_help() -> None:
    result = runner.invoke(cli.app, [])
    assert "Usage" in result.output
    assert "init" in result.output
