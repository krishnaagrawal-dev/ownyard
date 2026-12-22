import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
import typer

from fakes import ACCOUNT, DOWN, IDENTITY, LOGS, PLAN, STATUS, UP
from ownyard import output
from ownyard.engine_api import DownResult, EngineError, LogLine, StatusResult, UpResult
from ownyard.project import Problem, Project, ProjectError


def test_exit_codes_are_the_documented_values() -> None:
    assert (
        output.EXIT_OK,
        output.EXIT_UNEXPECTED,
        output.EXIT_USAGE,
        output.EXIT_AWS,
        output.EXIT_DECLINED,
    ) == (0, 1, 2, 3, 4)


def test_envelopes() -> None:
    assert output.success_envelope("up", {"a": 1}) == {
        "ok": True,
        "command": "up",
        "data": {"a": 1},
    }
    err = output.CommandError("some_code", "boom", ["x"], exit_code=3)
    assert output.error_envelope("up", err) == {
        "ok": False,
        "command": "up",
        "error": {"code": "some_code", "message": "boom", "details": [{"message": "x"}]},
    }


def test_error_from_engine_error_is_an_aws_error() -> None:
    err = output.error_from(EngineError("no_default_vpc", "no vpc", ["create one"]))
    assert (err.code, err.message, err.details, err.exit_code) == (
        "no_default_vpc",
        "no vpc",
        [{"message": "create one"}],
        output.EXIT_AWS,
    )


def test_error_from_not_implemented_is_exit_1() -> None:
    assert output.error_from(EngineError("not_implemented", "later")).exit_code == 1


def test_error_from_project_error_is_a_usage_error_with_every_problem() -> None:
    exc = ProjectError([Problem("name", "bad"), Problem("service.web.port", "worse")])
    err = output.error_from(exc)
    assert err.code == "invalid_project"
    assert err.exit_code == output.EXIT_USAGE
    assert err.details == [
        {"path": "name", "message": "bad"},
        {"path": "service.web.port", "message": "worse"},
    ]
    assert output.error_from(ProjectError([], "file_not_found")).code == "file_not_found"


def test_file_level_problems_have_no_path_in_details() -> None:
    err = output.error_from(ProjectError([Problem("", "invalid TOML: x")], "invalid_project"))
    assert err.details == [{"message": "invalid TOML: x"}]


def test_details_are_always_objects_with_a_message() -> None:
    err = output.CommandError("c", "m", ["bare", {"path": "a.b", "message": "tied"}])
    assert err.details == [{"message": "bare"}, {"path": "a.b", "message": "tied"}]


def test_error_from_unknown_exception_is_unexpected() -> None:
    err = output.error_from(RuntimeError("kaput"))
    assert (err.code, err.message, err.exit_code) == (
        "unexpected_error",
        "RuntimeError: kaput",
        output.EXIT_UNEXPECTED,
    )


def test_error_from_command_error_is_unchanged() -> None:
    original = output.CommandError("x", "y", exit_code=4)
    assert output.error_from(original) is original


def test_json_success_prints_exactly_one_object(capsys: pytest.CaptureFixture[str]) -> None:
    out = output.Output("status", json_mode=True)
    out.say("this is prose and must not appear")
    out.progress("working")
    out.success(output.Reply({"k": "v"}, "human text"))
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": True, "command": "status", "data": {"k": "v"}}
    assert captured.err == "working\n"


def test_human_success_prints_prose_only(capsys: pytest.CaptureFixture[str]) -> None:
    out = output.Output("status", json_mode=False)
    out.say("line one")
    out.success(output.Reply({"k": "v"}, "human text"))
    captured = capsys.readouterr()
    assert captured.out == "line one\nhuman text\n"
    assert captured.err == ""


def test_json_failure_goes_to_stdout_and_returns_the_exit_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = output.Output("up", json_mode=True).fail(EngineError("deploy_failed", "no", ["why"]))
    captured = capsys.readouterr()
    assert code == 3
    assert json.loads(captured.out) == {
        "ok": False,
        "command": "up",
        "error": {"code": "deploy_failed", "message": "no", "details": [{"message": "why"}]},
    }
    assert captured.err == ""


def test_human_failure_goes_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    exc = ProjectError([Problem("service.web.port", "too big"), Problem("", "whole file")])
    code = output.Output("validate", json_mode=False).fail(exc)
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err == (
        "error: 2 problems found in the project file\n"
        "  - service.web.port: too big\n"
        "  - whole file\n"
    )


def test_confirm_in_json_mode_never_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_a: object, **_k: object) -> bool:
        raise AssertionError("prompted in JSON mode")

    monkeypatch.setattr(typer, "confirm", explode)
    with pytest.raises(output.CommandError) as info:
        output.Output("up", json_mode=True).confirm("Deploy?", ["3 to create"])
    assert info.value.code == "confirmation_required"
    assert info.value.exit_code == output.EXIT_DECLINED
    assert info.value.details == [{"message": "3 to create"}]


def test_confirm_in_human_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    out = output.Output("up", json_mode=False)
    monkeypatch.setattr(typer, "confirm", lambda *_a, **_k: True)
    out.confirm("Deploy?", [])

    monkeypatch.setattr(typer, "confirm", lambda *_a, **_k: False)
    with pytest.raises(output.CommandError) as declined:
        out.confirm("Deploy?", [])
    assert (declined.value.code, declined.value.exit_code) == ("declined", 4)

    def abort(*_a: object, **_k: object) -> bool:
        raise typer.Abort()

    monkeypatch.setattr(typer, "confirm", abort)
    with pytest.raises(output.CommandError) as aborted:
        out.confirm("Deploy?", [])
    assert aborted.value.code == "declined"


def test_to_dict_is_json_serialisable_and_nested() -> None:
    data = PLAN.to_dict()
    assert data["monthly_cost"]["items"][0] == {
        "name": "Fargate service",
        "monthly_usd": 9.01,
        "note": "1 task, 0.25 vCPU, 0.5 GiB",
    }
    assert data["monthly_cost"]["total_usd"] == 21.42
    assert json.loads(json.dumps(data)) == data
    for result in (UP, DOWN, STATUS, *LOGS):
        assert json.loads(json.dumps(result.to_dict())) == result.to_dict()


def test_to_dict_formats_datetimes_as_iso_8601() -> None:
    line = LogLine(datetime(2026, 12, 22, 10, 0, 5, tzinfo=UTC), "stdout", "hi")
    assert line.to_dict() == {
        "timestamp": "2026-12-22T10:00:05+00:00",
        "stream": "stdout",
        "message": "hi",
    }
    ist = timezone(timedelta(hours=5, minutes=30))
    offset = LogLine(datetime(2026, 12, 22, 15, 30, tzinfo=ist), "stdout", "hi")
    assert offset.to_dict()["timestamp"] == "2026-12-22T15:30:00+05:30"


def test_to_dict_keeps_none() -> None:
    result = UpResult("u", "a", "i", None, 1.5, ACCOUNT, IDENTITY)
    assert result.to_dict()["database_endpoint"] is None


def test_result_dataclasses_are_frozen() -> None:
    with pytest.raises(AttributeError):
        UP.url = "other"  # type: ignore[misc]


WHO = f"AWS account {ACCOUNT} as {IDENTITY}, region us-east-1"
ACCOUNT_LINE = f"Account:  {ACCOUNT} ({IDENTITY})"


def test_render_plan() -> None:
    assert output.render_plan(PLAN, "us-east-1") == (
        f"{WHO}\n"
        "Plan: 7 to create, 1 to update, 0 to delete\n"
        "  aws:ecr/repository:app\n"
        "  aws:rds/instance:main\n"
        "\n"
        "Estimated monthly cost:\n"
        "  Fargate service        $9.01  1 task, 0.25 vCPU, 0.5 GiB\n"
        "  RDS db.t4g.micro      $12.41  20 GB\n"
        "  Total                 $21.42"
    )


def test_plan_summary() -> None:
    assert output.plan_summary(PLAN, "us-east-1") == [
        WHO,
        "7 to create, 1 to update, 0 to delete",
        "estimated cost $21.42 per month",
    ]


def test_render_up_with_and_without_database() -> None:
    text = output.render_up(UP)
    assert "URL:      https://myapp.example.com" in text
    assert "Database: myapp.abc.us-east-1.rds.amazonaws.com:5432" in text
    assert "Deployed in 95.4s" in text
    assert f"  {ACCOUNT_LINE}" in text
    no_db = UpResult(UP.url, UP.service_arn, UP.image, None, 1.0, ACCOUNT, IDENTITY)
    assert "Database" not in output.render_up(no_db)


def test_render_down() -> None:
    assert output.render_down(DOWN) == (
        "Removed 9 resources.\nDatabase snapshot: myapp-final-1\n"
        f"Kept (still running or stored, and still billed):\n  state bucket\n{ACCOUNT_LINE}"
    )
    assert output.render_down(DownResult(1, None, [], ACCOUNT, IDENTITY)) == (
        f"Removed 1 resource.\n{ACCOUNT_LINE}"
    )


def test_render_status() -> None:
    assert output.render_status(STATUS) == (
        "URL:      https://myapp.example.com\nTasks:    2 running, 2 desired\n"
        f"Database: available\n{ACCOUNT_LINE}"
    )
    gone = StatusResult(False, None, 0, 0, None, ACCOUNT, IDENTITY)
    assert output.render_status(gone) == f"Not deployed.\n{ACCOUNT_LINE}"


def test_render_log_line() -> None:
    assert output.render_log_line(LOGS[0]) == "2026-12-22T10:00:00+00:00 stdout listening on 8000"


def _project(*, database: bool) -> Project:
    data: dict[str, object] = {
        "name": "myapp",
        "region": "us-east-1",
        "service": {"web": {"port": 80}},
    }
    if database:
        data["database"] = {"main": {}}
    return Project.model_validate(data)


@pytest.mark.parametrize(
    ("delete", "snapshot", "needles"),
    [
        (False, True, ["NOT removed", "keeps costing money", "ownyard down --delete-database"]),
        (False, False, ["NOT removed", "keeps costing money"]),
        (True, True, ["DELETED after a final snapshot"]),
        (True, False, ["DELETED with NO final snapshot"]),
    ],
)
def test_down_summary_states_what_happens_to_the_database(
    delete: bool, snapshot: bool, needles: list[str]
) -> None:
    prompt, effect = output.down_summary(
        _project(database=True), delete_database=delete, final_snapshot=snapshot, account_id=ACCOUNT
    )
    assert "myapp" in prompt
    assert f"(AWS account {ACCOUNT})" in prompt
    for needle in needles:
        assert needle in effect
    assert "snapshot of it is taken" not in effect


def test_down_summary_without_a_database() -> None:
    _, effect = output.down_summary(
        _project(database=False), delete_database=False, final_snapshot=True, account_id=ACCOUNT
    )
    assert effect == "This project has no database."


def _boom() -> None:
    raise RuntimeError("kaput")


def test_debug_env_prints_the_traceback_to_stderr_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OWNYARD_DEBUG", "1")
    try:
        _boom()
    except RuntimeError as exc:
        code = output.Output("up", json_mode=True).fail(exc)
    captured = capsys.readouterr()
    assert code == 1
    assert json.loads(captured.out)["error"]["code"] == "unexpected_error"
    assert "Traceback" not in captured.out
    assert "Traceback" in captured.err
    assert "in _boom" in captured.err
    assert "RuntimeError: kaput" in captured.err


def test_no_traceback_without_the_debug_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("OWNYARD_DEBUG", raising=False)
    try:
        _boom()
    except RuntimeError as exc:
        output.Output("up", json_mode=False).fail(exc)
    assert "Traceback" not in capsys.readouterr().err


def test_debug_env_does_not_add_a_traceback_to_expected_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OWNYARD_DEBUG", "1")
    output.Output("up", json_mode=False).fail(EngineError("deploy_failed", "no"))
    assert "Traceback" not in capsys.readouterr().err
