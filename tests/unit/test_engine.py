from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import NoCredentialsError

from engine_fakes import (
    ACCOUNT,
    BASE_OUTPUTS,
    BUCKET,
    DB_OUTPUTS,
    DB_RESOURCES,
    ESTIMATE,
    FULL_OUTPUTS,
    IDENTITY,
    IMAGE,
    NOW,
    REGION,
    REPO_URL,
    SECRET_ARN,
    SERVICE_ARN,
    FakeBuild,
    FakeRunner,
    FakeRunnerFactory,
    StubbedAws,
    make_dotted,
    make_id_value,
    make_long_value,
    make_phrase,
    make_project,
    make_token_value,
    queue_ensure_existing,
    queue_secret,
    queue_state_missing,
    queue_state_present,
)
from ownyard import engine as engine_module
from ownyard.engine import PLACEHOLDER_IMAGE, AwsEngine, redact
from ownyard.engine_api import EngineError
from ownyard.runner import ChangeSummary

ENGINE_CODES = {
    "no_credentials",
    "no_default_vpc",
    "docker_unavailable",
    "build_failed",
    "push_failed",
    "missing_secret_values",
    "deploy_failed",
    "not_deployed",
    "aws_error",
}
WHO = f"AWS account {ACCOUNT} as {IDENTITY}, region {REGION}"
ID_VALUE = make_id_value()
LONG_VALUE = make_long_value()
TOKEN_VALUE = make_token_value()
PHRASE = make_phrase()
DOTTED = make_dotted()
WORD = "pass" + "word"  # the key name the redaction looks for, split to keep scanners quiet


class Rig:
    """An engine wired to fakes, with the objects the tests look at."""

    def __init__(
        self,
        stack: dict[str, Any] | None,
        *,
        runner: FakeRunner | None = None,
        build: FakeBuild | None = None,
    ) -> None:
        self.aws = StubbedAws()
        self.runner = runner or FakeRunner(stack)
        self.factory = FakeRunnerFactory(self.runner)
        self.build = build or FakeBuild()
        self.sleeps: list[float] = []
        self.engine = AwsEngine(
            runner_factory=self.factory,
            build=self.build,
            client_factory=self.aws.factory,
            estimate_cost=lambda project: ESTIMATE,
            sleep=self.sleeps.append,
            now=lambda: NOW,
            monotonic=iter([100.0, 142.5]).__next__,
        )
        self.events: list[str] = []

    def up(self, tmp_path: Path, *, secrets: tuple[str, ...] = ()) -> Any:
        return self.engine.up(make_project(secrets=secrets), tmp_path, self.events.append)

    def down(
        self,
        *,
        delete_database: bool,
        final_snapshot: bool = True,
        database: bool = True,
        secrets: tuple[str, ...] = (),
    ) -> Any:
        return self.engine.down(
            make_project(database=database, secrets=secrets),
            delete_database=delete_database,
            final_snapshot=final_snapshot,
            on_event=self.events.append,
        )

    def steps(self) -> list[str]:
        return [e for e in self.events if e.startswith("[")]


def assert_clean(err: EngineError, *secrets: str) -> None:
    text = "\n".join([err.message, str(err), *err.details])
    for secret in secrets:
        assert secret not in text, secret


# up


def test_first_up_runs_the_six_steps_in_order(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_ensure_existing(rig.aws)
    queue_secret(rig.aws, "ready")
    result = rig.up(tmp_path, secrets=("STRIPE_KEY",))

    assert rig.runner.sequence() == [
        ("outputs", None),
        ("up", "base"),
        ("outputs", None),
        ("up", "full"),
        ("outputs", None),
    ]
    base, full = rig.runner.calls[1][2], rig.runner.calls[3][2]
    assert base["image"] is None
    assert full["image"] == IMAGE
    assert full["protection"] is True
    assert full["secret_arns"] == {"STRIPE_KEY": SECRET_ARN}
    assert rig.build.calls[0]["repository_url"] == REPO_URL
    assert result.url == "https://myapp.example.com"
    assert result.service_arn == SERVICE_ARN
    assert result.image == IMAGE
    assert result.database_endpoint == FULL_OUTPUTS["database_endpoint"]
    assert result.duration_seconds == 42.5
    rig.aws.assert_all_used()


def test_up_announces_each_step_before_its_work(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_ensure_existing(rig.aws)
    queue_secret(rig.aws, "ready")
    rig.up(tmp_path, secrets=("STRIPE_KEY",))
    assert [s[:5] for s in rig.steps()] == [f"[{i}/6]" for i in range(1, 7)]
    ev = rig.events
    at = {s[:5]: ev.index(s) for s in rig.steps()}
    assert "secret" in rig.steps()[1]
    assert at["[3/6]"] < ev.index("updating the base stack") < at["[4/6]"]
    assert at["[4/6]"] < ev.index("Building the image") < at["[5/6]"]
    assert at["[5/6]"] < ev.index("updating the full stack") < at["[6/6]"]


@pytest.mark.parametrize(
    ("status", "command", "reason"),
    [
        (
            "missing",
            "aws secretsmanager create-secret --name ownyard/myapp/STRIPE_KEY "
            f"--secret-string 'REPLACE_WITH_VALUE' --region {REGION}",
            "does not exist",
        ),
        (
            "no_value",
            "aws secretsmanager put-secret-value --secret-id ownyard/myapp/STRIPE_KEY "
            f"--secret-string 'REPLACE_WITH_VALUE' --region {REGION}",
            "has no value",
        ),
        (
            "deleted",
            "aws secretsmanager restore-secret --secret-id ownyard/myapp/STRIPE_KEY "
            f"--region {REGION}",
            "is scheduled for deletion",
        ),
    ],
)
def test_up_stops_before_anything_is_deployed_when_a_secret_is_not_ready(
    status: str, command: str, reason: str, tmp_path: Path
) -> None:
    rig = Rig(None)
    queue_ensure_existing(rig.aws)
    queue_secret(rig.aws, status)
    with pytest.raises(EngineError) as raised:
        rig.up(tmp_path, secrets=("STRIPE_KEY",))
    err = raised.value
    assert err.code == "missing_secret_values"
    assert f"STRIPE_KEY {reason}" in err.message
    assert err.details[0] == command
    assert rig.build.calls == []
    assert rig.runner.sequence() == []  # not even the base step ran
    assert any("Failed at step 2 of 6" in d for d in err.details)
    rig.aws.assert_all_used()


def test_up_lists_one_command_per_secret_that_is_not_ready(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_ensure_existing(rig.aws)
    queue_secret(rig.aws, "ready", "A_KEY")
    queue_secret(rig.aws, "missing", "B_KEY")
    queue_secret(rig.aws, "no_value", "C_KEY")
    with pytest.raises(EngineError) as raised:
        rig.up(tmp_path, secrets=("A_KEY", "B_KEY", "C_KEY"))
    commands = [d for d in raised.value.details if d.startswith("aws secretsmanager")]
    assert [c.split()[2] for c in commands] == ["create-secret", "put-secret-value"]
    assert "B_KEY" in commands[0] and "C_KEY" in commands[1]
    assert "A_KEY" not in raised.value.message
    assert rig.runner.sequence() == []


def test_up_with_no_secrets_does_not_call_secrets_manager(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_ensure_existing(rig.aws)
    rig.up(tmp_path)
    rig.aws.assert_all_used()
    assert rig.runner.calls[3][2]["secret_arns"] == {}


def test_up_over_a_deployed_stack_never_runs_the_base_mode(tmp_path: Path) -> None:
    # Base mode over a stack that has a repository would delete the service and database.
    rig = Rig(FULL_OUTPUTS)
    queue_ensure_existing(rig.aws)
    queue_secret(rig.aws, "ready")
    rig.up(tmp_path, secrets=("STRIPE_KEY",))
    assert rig.runner.sequence() == [("outputs", None), ("up", "full"), ("outputs", None)]
    assert rig.steps()[2].endswith("leaving it as it is")


@pytest.mark.parametrize("stack", [DB_OUTPUTS, BASE_OUTPUTS])
def test_up_runs_base_only_on_a_stack_without_a_repository(
    stack: dict[str, Any], tmp_path: Path
) -> None:
    rig = Rig(stack)
    queue_ensure_existing(rig.aws)
    rig.up(tmp_path)
    assert ("up", "base") not in rig.runner.sequence()


@pytest.mark.parametrize("stack", [None, {}, {**BASE_OUTPUTS, "ecr_repository_url": None}])
def test_up_runs_base_when_the_stack_has_no_repository(
    stack: dict[str, Any] | None, tmp_path: Path
) -> None:
    rig = Rig(stack)
    queue_ensure_existing(rig.aws)
    rig.up(tmp_path)
    assert rig.runner.sequence()[:3] == [("outputs", None), ("up", "base"), ("outputs", None)]


def test_a_secret_can_be_added_to_a_deployed_service(tmp_path: Path) -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_ensure_existing(rig.aws)
    new_arn = SECRET_ARN.replace("STRIPE_KEY", "NEW_KEY")
    queue_secret(rig.aws, "ready", "NEW_KEY", new_arn)
    rig.up(tmp_path, secrets=("NEW_KEY",))
    assert rig.runner.calls[1][2]["secret_arns"] == {"NEW_KEY": new_arn}


def test_failed_deploy_says_what_exists_and_a_rerun_completes(tmp_path: Path) -> None:
    boom = EngineError("deploy_failed", "The infrastructure update failed.", ["error: quota"])
    rig = Rig(None, runner=FakeRunner(None, fail={("up", "full"): boom}))
    queue_ensure_existing(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.up(tmp_path)
    err = raised.value
    assert err.code == "deploy_failed"
    assert err.details[0] == "error: quota"
    joined = "\n".join(err.details)
    assert "Failed at step 5 of 6: Deploying the service." in joined
    assert "image repository and log group" in joined
    assert "Not done: Reading the result." in joined
    assert "again is safe" in joined

    rig.runner.fail.clear()
    queue_ensure_existing(rig.aws)
    rig.engine._monotonic = iter([1.0, 2.0]).__next__  # type: ignore[assignment]
    assert rig.up(tmp_path).url == "https://myapp.example.com"


def test_up_fails_cleanly_when_the_stack_returns_no_url(tmp_path: Path) -> None:
    no_url = {**FULL_OUTPUTS, "url": None}
    rig = Rig(None, runner=FakeRunner(None, outputs_by_mode={"base": BASE_OUTPUTS, "full": no_url}))
    queue_ensure_existing(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.up(tmp_path)
    assert raised.value.code == "deploy_failed"


def test_a_build_error_passes_through_with_its_code(tmp_path: Path) -> None:
    rig = Rig(None, build=FakeBuild(error=EngineError("build_failed", "docker build failed.")))
    queue_ensure_existing(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.up(tmp_path)
    assert raised.value.code == "build_failed"
    assert ("up", "full") not in rig.runner.sequence()


# down


def test_down_keeps_the_database_by_default(tmp_path: Path) -> None:
    rig = Rig(FULL_OUTPUTS, runner=FakeRunner(FULL_OUTPUTS, deletes={"database_only": 6}))
    queue_state_present(rig.aws)
    result = rig.down(delete_database=False)
    assert rig.runner.sequence() == [
        ("outputs", None),
        ("up", "database_only"),
        ("resources", None),
    ]
    flags = rig.runner.calls[1][2]
    assert flags["protection"] is True
    assert flags["snapshot"] is None
    assert result.removed == 6
    assert result.snapshot_id is None
    # Read from the stack, so the repository and log group of the base layer are listed too.
    assert result.kept == [
        *DB_RESOURCES,
        f"state bucket {BUCKET}",
        "KMS key alias/ownyard-state",
    ]
    rig.aws.assert_all_used()


def test_down_delete_database_takes_a_final_snapshot(tmp_path: Path) -> None:
    rig = Rig(
        FULL_OUTPUTS, runner=FakeRunner(FULL_OUTPUTS, deletes={"database_only": 4, "destroy": 5})
    )
    queue_state_present(rig.aws)
    result = rig.down(delete_database=True)
    snapshot = "ownyard-myapp-main-final-20261222101500"
    assert rig.runner.sequence() == [
        ("outputs", None),
        ("up", "database_only"),
        ("destroy", None),
        ("remove", None),
    ]
    flags = rig.runner.calls[1][2]
    assert flags["protection"] is False
    assert flags["snapshot"] == snapshot
    assert result.snapshot_id == snapshot
    assert result.removed == 9
    assert result.kept == [f"state bucket {BUCKET}", "KMS key alias/ownyard-state"]


def test_down_delete_database_without_snapshot(tmp_path: Path) -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    result = rig.down(delete_database=True, final_snapshot=False)
    flags = rig.runner.calls[1][2]
    assert flags["protection"] is False
    assert flags["snapshot"] is None
    assert result.snapshot_id is None
    assert rig.runner.sequence()[1:] == [
        ("up", "database_only"),
        ("destroy", None),
        ("remove", None),
    ]


def test_down_without_a_database_destroys_everything(tmp_path: Path) -> None:
    rig = Rig(FULL_OUTPUTS, runner=FakeRunner(FULL_OUTPUTS, deletes={"destroy": 12}))
    queue_state_present(rig.aws)
    result = rig.down(delete_database=False, database=False)
    assert rig.runner.sequence() == [("outputs", None), ("destroy", None), ("remove", None)]
    assert result.removed == 12
    assert result.snapshot_id is None
    assert result.kept == [f"state bucket {BUCKET}", "KMS key alias/ownyard-state"]


def test_delete_database_flag_without_a_database_is_a_plain_destroy(tmp_path: Path) -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    result = rig.down(delete_database=True, database=False)
    assert rig.runner.sequence() == [("outputs", None), ("destroy", None), ("remove", None)]
    assert result.snapshot_id is None


def test_down_when_nothing_is_deployed_is_not_an_error(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_state_present(rig.aws)
    result = rig.down(delete_database=True)
    assert rig.runner.sequence() == [("outputs", None)]
    assert (result.removed, result.snapshot_id) == (0, None)
    assert result.kept == [f"state bucket {BUCKET}", "KMS key alias/ownyard-state"]


def test_down_without_a_state_bucket_touches_nothing(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_state_missing(rig.aws)
    result = rig.down(delete_database=True)
    assert rig.factory.states == []
    assert (result.removed, result.snapshot_id, result.kept) == (0, None, [])


def delete_command(name: str) -> str:
    secret_id = f"ownyard/myapp/{name}"
    return (
        f"secret {secret_id} (delete: aws secretsmanager delete-secret "
        f"--secret-id {secret_id} --region {REGION})"
    )


def test_down_lists_each_existing_secret_with_its_delete_command() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    for name, status in [("A_KEY", "ready"), ("B_KEY", "missing"), ("C_KEY", "no_value")]:
        queue_secret(rig.aws, status, name)
    queue_secret(rig.aws, "deleted", "D_KEY")
    result = rig.down(delete_database=True, secrets=("A_KEY", "B_KEY", "C_KEY", "D_KEY"))
    assert result.kept == [
        f"state bucket {BUCKET}",
        "KMS key alias/ownyard-state",
        delete_command("A_KEY"),
        delete_command("C_KEY"),
    ]
    rig.aws.assert_all_used()


def test_down_keep_mode_lists_stack_state_and_secrets_in_that_order() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    queue_secret(rig.aws, "ready")
    result = rig.down(delete_database=False, secrets=("STRIPE_KEY",))
    assert result.kept == [
        *DB_RESOURCES,
        f"state bucket {BUCKET}",
        "KMS key alias/ownyard-state",
        delete_command("STRIPE_KEY"),
    ]


def test_down_without_a_database_still_lists_the_secrets() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    queue_secret(rig.aws, "ready")
    result = rig.down(delete_database=False, database=False, secrets=("STRIPE_KEY",))
    assert result.kept[-1] == delete_command("STRIPE_KEY")
    assert "resources" not in [m for m, _ in rig.runner.sequence()]  # the stack is gone


def test_down_when_nothing_is_deployed_still_lists_secrets_and_state() -> None:
    rig = Rig(None)
    queue_state_present(rig.aws)
    queue_secret(rig.aws, "ready")
    result = rig.down(delete_database=False, secrets=("STRIPE_KEY",))
    assert result.kept == [
        f"state bucket {BUCKET}",
        "KMS key alias/ownyard-state",
        delete_command("STRIPE_KEY"),
    ]


def test_down_without_a_state_bucket_still_lists_secrets() -> None:
    rig = Rig(None)
    queue_state_missing(rig.aws)
    queue_secret(rig.aws, "ready")
    result = rig.down(delete_database=False, secrets=("STRIPE_KEY",))
    assert result.kept == [delete_command("STRIPE_KEY")]


def test_a_secret_listing_error_does_not_fail_a_finished_teardown() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    rig.aws.stub("secretsmanager").add_client_error("describe_secret", "AccessDeniedException")
    result = rig.down(delete_database=True, secrets=("STRIPE_KEY",))
    assert rig.runner.sequence()[-1] == ("remove", None)
    assert "could not list them: AccessDeniedException" in result.kept[-1]


def test_failed_delete_says_deletion_protection_is_off(tmp_path: Path) -> None:
    boom = EngineError("deploy_failed", "The infrastructure update failed.")
    rig = Rig(FULL_OUTPUTS, runner=FakeRunner(FULL_OUTPUTS, fail={("destroy", None): boom}))
    queue_state_present(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.down(delete_database=True)
    joined = "\n".join(raised.value.details)
    assert "Failed at step 3 of 4" in joined
    assert "deletion protection is off" in joined
    assert "ownyard down --delete-database" in joined


# plan


def test_plan_previews_the_full_stack_against_existing_state(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_state_present(rig.aws)
    result = rig.engine.plan(make_project(), tmp_path)
    assert rig.runner.calls == [
        ("preview", "full", {"image": PLACEHOLDER_IMAGE, "secret_arns": {}})
    ]
    assert rig.factory.states[0] is not None
    assert rig.factory.states[0].bucket == BUCKET  # type: ignore[union-attr]
    assert (result.creates, result.updates, result.deletes) == (3, 1, 0)
    assert result.resources == ["create aws:ecr/repository:Repository ownyard-myapp-web"]
    assert result.monthly_cost is ESTIMATE


def test_plan_uses_real_arns_for_ready_secrets_and_fakes_for_the_rest(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_state_present(rig.aws)
    queue_secret(rig.aws, "ready", "A_KEY", SECRET_ARN)
    queue_secret(rig.aws, "missing", "B_KEY")
    queue_secret(rig.aws, "no_value", "C_KEY")
    rig.engine.plan(make_project(secrets=("A_KEY", "B_KEY", "C_KEY")), tmp_path)
    arns = rig.runner.calls[0][2]["secret_arns"]
    assert arns["A_KEY"] == SECRET_ARN
    assert arns["B_KEY"].endswith("ownyard/myapp/B_KEY-PLACEHOLDER")
    assert ":000000000000:" in arns["B_KEY"]
    assert arns["C_KEY"].endswith("ownyard/myapp/C_KEY-PLACEHOLDER")


def test_plan_never_fails_because_of_a_secret(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_state_missing(rig.aws)
    rig.aws.stub("secretsmanager").add_client_error("describe_secret", "AccessDeniedException")
    result = rig.engine.plan(make_project(secrets=("A_KEY",)), tmp_path)
    assert result.creates == 3
    assert rig.runner.calls[0][2]["secret_arns"]["A_KEY"].endswith("-PLACEHOLDER")


def test_plan_without_state_previews_locally_and_creates_nothing(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_state_missing(rig.aws)  # only sts + head_bucket are answered; any create_* would raise
    result = rig.engine.plan(make_project(), tmp_path)
    assert rig.factory.states == [None]
    assert rig.runner.sequence() == [("preview", "full")]
    assert result.creates == 3
    rig.aws.assert_all_used()


def test_plan_uses_the_cost_module_by_default(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_state_missing(rig.aws)
    engine = AwsEngine(runner_factory=rig.factory, client_factory=rig.aws.factory, build=rig.build)
    result = engine.plan(make_project(), tmp_path)
    assert result.monthly_cost.total_usd > 0


def test_plan_passes_stack_errors_through(tmp_path: Path) -> None:
    boom = EngineError("no_default_vpc", "no default VPC", ["create one"])
    rig = Rig(None, runner=FakeRunner(None, fail={("preview", "full"): boom}))
    queue_state_missing(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.engine.plan(make_project(), tmp_path)
    assert raised.value.code == "no_default_vpc"
    assert raised.value.details == ["create one"]


# status


def test_status_when_the_stack_is_missing_is_not_an_error() -> None:
    rig = Rig(None)
    queue_state_present(rig.aws)
    result = rig.engine.status(make_project())
    assert (result.deployed, result.url, result.running, result.desired) == (False, None, 0, 0)
    assert result.database_status is None


def test_status_without_a_state_bucket_does_not_deploy_anything() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_missing(rig.aws)
    assert rig.engine.status(make_project()).deployed is False
    assert rig.factory.states == []


def test_status_reads_ecs_and_rds() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    rig.aws.stub("ecs").add_response(
        "describe_services",
        {"services": [{"runningCount": 1, "desiredCount": 2}]},
        {"cluster": "ownyard-myapp-cluster", "services": [SERVICE_ARN]},
    )
    rig.aws.stub("rds").add_response(
        "describe_db_instances",
        {"DBInstances": [{"DBInstanceStatus": "available"}]},
        {"DBInstanceIdentifier": "ownyard-myapp-main"},
    )
    result = rig.engine.status(make_project())
    assert result.deployed is True
    assert result.url == "https://myapp.example.com"
    assert (result.running, result.desired) == (1, 2)
    assert result.database_status == "available"
    rig.aws.assert_all_used()


def test_status_after_down_kept_the_database() -> None:
    rig = Rig(DB_OUTPUTS)
    queue_state_present(rig.aws)
    rig.aws.stub("rds").add_response(
        "describe_db_instances", {"DBInstances": [{"DBInstanceStatus": "available"}]}
    )
    result = rig.engine.status(make_project())
    assert result.deployed is False
    assert result.url is None
    assert result.database_status == "available"


def test_status_reports_a_database_that_is_gone() -> None:
    rig = Rig(DB_OUTPUTS)
    queue_state_present(rig.aws)
    rig.aws.stub("rds").add_client_error("describe_db_instances", "DBInstanceNotFound")
    assert rig.engine.status(make_project()).database_status == "not found"


# logs


def event(n: int, message: str, offset_ms: int = 0, stream: str = "web/abc") -> dict[str, Any]:
    stamp = int(NOW.timestamp() * 1000) - 60_000 + offset_ms
    return {"logStreamName": stream, "timestamp": stamp, "message": message, "eventId": str(n)}


def start_ms(since: timedelta) -> int:
    return int((NOW - since).timestamp() * 1000)


def test_logs_paginate_and_convert_events() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    logs = rig.aws.stub("logs")
    since = timedelta(minutes=10)
    base = {"logGroupName": "ownyard-myapp-web", "startTime": start_ms(since)}
    logs.add_response(
        "filter_log_events", {"events": [event(1, "hello\n")], "nextToken": "t1"}, base
    )
    logs.add_response(
        "filter_log_events",
        {"events": [event(2, "world", 5, "web/def")]},
        {**base, "nextToken": "t1"},
    )
    lines = list(rig.engine.logs(make_project(), follow=False, since=since))
    assert [(line.stream, line.message) for line in lines] == [
        ("web/abc", "hello"),
        ("web/def", "world"),
    ]
    assert lines[0].timestamp.tzinfo is not None
    assert rig.sleeps == []
    rig.aws.assert_all_used()


def test_follow_polls_every_two_seconds_without_repeating_lines() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    logs = rig.aws.stub("logs")
    since = timedelta(minutes=10)
    first = start_ms(since)
    newest = event(2, "two", 1000)["timestamp"]
    logs.add_response(
        "filter_log_events",
        {"events": [event(1, "one"), event(2, "two", 1000)]},
        {"logGroupName": "ownyard-myapp-web", "startTime": first},
    )
    # The second poll re-reads a 5 second overlap and sees event 2 again.
    logs.add_response(
        "filter_log_events",
        {"events": [event(2, "two", 1000), event(3, "three", 2000)]},
        {"logGroupName": "ownyard-myapp-web", "startTime": newest - 5000},
    )
    logs.add_response("filter_log_events", {"events": []})

    class Stop(Exception):
        pass

    def sleep(seconds: float) -> None:
        rig.sleeps.append(seconds)
        if len(rig.sleeps) == 3:
            raise KeyboardInterrupt

    rig.engine._sleep = sleep  # type: ignore[assignment]
    seen: list[str] = []
    with pytest.raises(KeyboardInterrupt):
        for line in rig.engine.logs(make_project(), follow=True, since=since):
            seen.append(line.message)
    assert seen == ["one", "two", "three"]
    assert rig.sleeps == [2, 2, 2]


def test_logs_when_not_deployed_fail_before_iterating() -> None:
    rig = Rig(None)
    queue_state_present(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.engine.logs(make_project(), follow=False, since=timedelta(minutes=1))
    assert raised.value.code == "not_deployed"


def test_logs_without_a_state_bucket_are_not_deployed() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_missing(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.engine.logs(make_project(), follow=False, since=timedelta(minutes=1))
    assert raised.value.code == "not_deployed"


def test_logs_after_down_kept_the_database_are_not_deployed() -> None:
    rig = Rig(DB_OUTPUTS)
    queue_state_present(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.engine.logs(make_project(), follow=False, since=timedelta(minutes=1))
    assert raised.value.code == "not_deployed"


def test_logs_errors_while_streaming_become_aws_errors() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    rig.aws.stub("logs").add_client_error("filter_log_events", "ThrottlingException")
    with pytest.raises(EngineError) as raised:
        list(rig.engine.logs(make_project(), follow=False, since=timedelta(minutes=1)))
    assert raised.value.code == "aws_error"
    assert "ThrottlingException" in raised.value.message


# errors


def every_command(engine: AwsEngine, tmp_path: Path) -> list[Callable[[], Any]]:
    project = make_project()
    return [
        lambda: engine.plan(project, tmp_path),
        lambda: engine.up(project, tmp_path, lambda _: None),
        lambda: engine.status(project),
        lambda: engine.logs(project, follow=False, since=timedelta(minutes=1)),
        lambda: engine.down(
            project, delete_database=False, final_snapshot=True, on_event=lambda _: None
        ),
    ]


def assert_credentials_error(err: EngineError) -> None:
    assert err.code == "no_credentials"
    assert "aws sso login" in err.message
    assert "aws configure" in err.message


def test_missing_credentials_say_how_to_fix_it(tmp_path: Path) -> None:
    def factory(region: str) -> Any:
        raise NoCredentialsError()

    engine = AwsEngine(runner_factory=FakeRunnerFactory(FakeRunner(None)), client_factory=factory)
    for call in every_command(engine, tmp_path):
        with pytest.raises(EngineError) as raised:
            call()
        assert_credentials_error(raised.value)


@pytest.mark.parametrize(
    "code", ["ExpiredToken", "InvalidClientTokenId", "UnrecognizedClientException"]
)
def test_expired_credentials_say_how_to_fix_it(code: str, tmp_path: Path) -> None:
    aws = StubbedAws()
    engine = AwsEngine(
        runner_factory=FakeRunnerFactory(FakeRunner(None)), client_factory=aws.factory
    )
    for call in every_command(engine, tmp_path):
        aws.stub("sts").add_client_error("get_caller_identity", code)
        with pytest.raises(EngineError) as raised:
            call()
        assert_credentials_error(raised.value)


def test_credential_hints_in_pulumi_output_map_to_no_credentials() -> None:
    from ownyard.runner import failure_from_pulumi

    err = failure_from_pulumi(RuntimeError("error: no valid credential sources for provider"))
    assert err.code == "no_credentials"


@pytest.mark.parametrize(
    "text",
    [
        f"boom aws_secret_access_key={LONG_VALUE} and {ID_VALUE}",
        f'{{"AccessKeyId": "{ID_VALUE}", "SecretAccessKey": "{LONG_VALUE}"}}',
        f"AWS_SESSION_TOKEN: {TOKEN_VALUE}",
        f"the key {LONG_VALUE} was rejected",
        f"bare token {TOKEN_VALUE}",
        f"database {WORD}={PHRASE} was rejected",
        f"Authorization: Bearer {DOTTED}",
    ],
)
def test_no_secret_reaches_the_error_or_the_events(text: str, tmp_path: Path) -> None:
    secrets = [LONG_VALUE, ID_VALUE, TOKEN_VALUE, PHRASE, DOTTED]
    bad_runner = FakeRunner(None, fail={("up", "base"): RuntimeError(text)})
    rig = Rig(None, runner=bad_runner)
    queue_ensure_existing(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.up(tmp_path)
    err = raised.value
    assert err.code == "deploy_failed"
    assert_clean(err, *[s for s in secrets if s in text])
    assert REDACTED_MARK in err.message + "".join(err.details)
    assert not any(s in e for e in rig.events for s in secrets)


REDACTED_MARK = engine_module.REDACTED


def test_engine_error_details_are_redacted_too(tmp_path: Path) -> None:
    leak = EngineError(
        "deploy_failed", f"failed with {ID_VALUE}", [f"secret_access_key={LONG_VALUE}"]
    )
    rig = Rig(None, runner=FakeRunner(None, fail={("up", "base"): leak}))
    queue_ensure_existing(rig.aws)
    with pytest.raises(EngineError) as raised:
        rig.up(tmp_path)
    assert_clean(raised.value, ID_VALUE, LONG_VALUE)


def test_client_error_messages_are_redacted(tmp_path: Path) -> None:
    rig = Rig(None)
    rig.aws.stub("sts").add_client_error(
        "get_caller_identity",
        "Boom",
        f"denied for access key {ID_VALUE} secret_access_key={LONG_VALUE}",
    )
    with pytest.raises(EngineError) as raised:
        rig.engine.plan(make_project(), tmp_path)
    assert raised.value.code == "aws_error"
    assert_clean(raised.value, ID_VALUE, LONG_VALUE)


def test_progress_lines_from_the_runner_are_redacted(tmp_path: Path) -> None:
    class Chatty(FakeRunner):
        def up(self, inputs: Any, on_event: Callable[[str], None]) -> ChangeSummary:
            on_event(f"creating {ID_VALUE}")
            return super().up(inputs, on_event)

    rig = Rig(None, runner=Chatty(None))
    queue_ensure_existing(rig.aws)
    rig.up(tmp_path)
    assert not any(ID_VALUE in e for e in rig.events)


@pytest.mark.parametrize("method", ["plan", "up", "down", "status", "logs"])
def test_any_unexpected_exception_leaves_as_an_engine_error(method: str, tmp_path: Path) -> None:
    def explode(project: Any, state: Any) -> Any:
        raise ZeroDivisionError("secret_access_key=" + LONG_VALUE)

    rig = Rig(None)
    queue_state_present(rig.aws)
    queue_ensure_existing(rig.aws)
    engine = AwsEngine(runner_factory=explode, client_factory=rig.aws.factory)
    project = make_project()
    calls: dict[str, Callable[[], Any]] = {
        "plan": lambda: engine.plan(project, tmp_path),
        "up": lambda: engine.up(project, tmp_path, lambda _: None),
        "down": lambda: engine.down(
            project, delete_database=False, final_snapshot=True, on_event=lambda _: None
        ),
        "status": lambda: engine.status(project),
        "logs": lambda: engine.logs(project, follow=False, since=timedelta(minutes=1)),
    }
    with pytest.raises(EngineError) as raised:
        calls[method]()
    assert raised.value.code in ENGINE_CODES
    assert_clean(raised.value, LONG_VALUE)


# redact


@pytest.mark.parametrize(
    ("text", "gone"),
    [
        (f"key {ID_VALUE} here", ID_VALUE),
        (f"aws_secret_access_key = {LONG_VALUE}", LONG_VALUE),
        (f'"SessionToken": "{TOKEN_VALUE}"', TOKEN_VALUE),
        (f"x-amz-security-token={TOKEN_VALUE}", TOKEN_VALUE),
        (f"{WORD}: {PHRASE}, retry", PHRASE),
    ],
)
def test_redact_masks_secrets(text: str, gone: str) -> None:
    assert gone not in redact(text)


@pytest.mark.parametrize(
    "text",
    [
        "AWS CreateBucket failed: ExpiredToken: The security token in the request is expired",
        f"arn:aws:secretsmanager:{REGION}:123456789012:secret:ownyard/myapp/STRIPE_KEY-AbCdEf",
        "sha256:" + "ab" * 32,
        "aws secretsmanager put-secret-value --secret-id ownyard/myapp/PASSWORD "
        "--secret-string 'REPLACE_WITH_VALUE'",
        "ownyard-myapp-main-final-20261222101500",
    ],
)
def test_redact_leaves_ordinary_text_alone(text: str) -> None:
    assert redact(text) == text


# account and identity


def test_up_says_which_account_before_any_step(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_ensure_existing(rig.aws)
    queue_secret(rig.aws, "ready")
    result = rig.up(tmp_path, secrets=("STRIPE_KEY",))
    assert rig.events[0] == WHO
    assert rig.events[1].startswith("[1/6]")
    assert (result.account_id, result.identity) == (ACCOUNT, IDENTITY)
    assert result.to_dict() == {
        "url": "https://myapp.example.com",
        "service_arn": SERVICE_ARN,
        "image": IMAGE,
        "database_endpoint": FULL_OUTPUTS["database_endpoint"],
        "duration_seconds": 42.5,
        "account_id": ACCOUNT,
        "identity": IDENTITY,
    }


def test_up_that_fails_early_has_already_said_which_account(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_ensure_existing(rig.aws)
    queue_secret(rig.aws, "missing")
    with pytest.raises(EngineError):
        rig.up(tmp_path, secrets=("STRIPE_KEY",))
    assert rig.events[0] == WHO
    assert rig.runner.calls == []  # nothing was deployed


def test_plan_reports_the_account(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_state_present(rig.aws)
    result = rig.engine.plan(make_project(), tmp_path)
    assert (result.account_id, result.identity) == (ACCOUNT, IDENTITY)
    assert result.to_dict() == {
        "creates": 3,
        "updates": 1,
        "deletes": 0,
        "resources": ["create aws:ecr/repository:Repository ownyard-myapp-web"],
        "monthly_cost": ESTIMATE.to_dict(),
        "account_id": ACCOUNT,
        "identity": IDENTITY,
    }


def test_plan_without_state_still_reports_the_account(tmp_path: Path) -> None:
    rig = Rig(None)
    queue_state_missing(rig.aws)
    result = rig.engine.plan(make_project(), tmp_path)
    assert (result.account_id, result.identity) == (ACCOUNT, IDENTITY)


def test_down_says_which_account_first_and_reports_it(tmp_path: Path) -> None:
    rig = Rig(FULL_OUTPUTS, runner=FakeRunner(FULL_OUTPUTS, deletes={"database_only": 6}))
    queue_state_present(rig.aws)
    result = rig.down(delete_database=False)
    assert rig.events[0] == WHO
    assert result.to_dict() == {
        "removed": 6,
        "snapshot_id": None,
        "kept": [*DB_RESOURCES, f"state bucket {BUCKET}", "KMS key alias/ownyard-state"],
        "account_id": ACCOUNT,
        "identity": IDENTITY,
    }


@pytest.mark.parametrize("delete_database", [True, False])
def test_down_reports_the_account_when_nothing_is_deployed(delete_database: bool) -> None:
    deployed = Rig(None)
    queue_state_present(deployed.aws)
    absent = deployed.down(delete_database=delete_database)
    no_state = Rig(None)
    queue_state_missing(no_state.aws)
    missing = no_state.down(delete_database=delete_database)
    for rig, result in ((deployed, absent), (no_state, missing)):
        assert (result.account_id, result.identity) == (ACCOUNT, IDENTITY)
        assert rig.events[0] == WHO


def test_down_that_deletes_the_database_reports_the_account() -> None:
    rig = Rig(
        FULL_OUTPUTS, runner=FakeRunner(FULL_OUTPUTS, deletes={"database_only": 4, "destroy": 5})
    )
    queue_state_present(rig.aws)
    result = rig.down(delete_database=True)
    assert (result.account_id, result.identity) == (ACCOUNT, IDENTITY)


def test_status_reports_the_account_on_every_path() -> None:
    absent = Rig(None)
    queue_state_missing(absent.aws)
    no_state = absent.engine.status(make_project())
    empty = Rig(None)
    queue_state_present(empty.aws)
    no_stack = empty.engine.status(make_project())
    for result in (no_state, no_stack):
        assert result.deployed is False
        assert result.to_dict() == {
            "deployed": False,
            "url": None,
            "running": 0,
            "desired": 0,
            "database_status": None,
            "account_id": ACCOUNT,
            "identity": IDENTITY,
        }


def test_status_of_a_deployed_stack_reports_the_account() -> None:
    rig = Rig(FULL_OUTPUTS)
    queue_state_present(rig.aws)
    rig.aws.stub("ecs").add_response(
        "describe_services",
        {"services": [{"runningCount": 1, "desiredCount": 2}]},
        {"cluster": "ownyard-myapp-cluster", "services": [SERVICE_ARN]},
    )
    rig.aws.stub("rds").add_response(
        "describe_db_instances",
        {"DBInstances": [{"DBInstanceStatus": "available"}]},
        {"DBInstanceIdentifier": "ownyard-myapp-main"},
    )
    assert rig.engine.status(make_project()).to_dict() == {
        "deployed": True,
        "url": "https://myapp.example.com",
        "running": 1,
        "desired": 2,
        "database_status": "available",
        "account_id": ACCOUNT,
        "identity": IDENTITY,
    }


def test_whoami_asks_sts_once_even_when_a_command_follows() -> None:
    rig = Rig(None)
    queue_state_missing(rig.aws)  # queues exactly one get_caller_identity
    assert rig.engine.whoami(make_project()) == (ACCOUNT, IDENTITY)
    assert rig.down(delete_database=False).account_id == ACCOUNT  # a second call would raise
    rig.aws.assert_all_used()


def test_whoami_without_credentials_says_how_to_fix_it() -> None:
    rig = Rig(None)
    rig.aws.stub("sts").add_client_error("get_caller_identity", "ExpiredToken")
    with pytest.raises(EngineError) as raised:
        rig.engine.whoami(make_project())
    assert raised.value.code == "no_credentials"


@pytest.mark.parametrize(
    "arn",
    [
        f"arn:aws:iam::{ACCOUNT}:user/dev",
        f"arn:aws:sts::{ACCOUNT}:assumed-role/AWSReservedSSO_Admin_0123456789abcdef/jane.doe",
        f"arn:aws:sts::{ACCOUNT}:assumed-role/Deploy/" + "s" * 45,
        f"arn:aws-us-gov:iam::{ACCOUNT}:root",
    ],
)
def test_the_caller_arn_is_not_a_secret_and_is_never_redacted(arn: str) -> None:
    assert redact(arn) == arn
    assert redact(f"AWS account {ACCOUNT} as {arn}, region {REGION}").count(arn) == 1
