"""Runner tests that need no Pulumi CLI: event folding, error mapping, the CLI-missing guard."""

import os
import subprocess
import sys
from typing import Any

import pytest
from pulumi.automation.events import (
    EngineEvent,
    OpType,
    ResourcePreEvent,
    StepEventMetadata,
)

from engine_fakes import make_project, state_info
from ownyard.engine_api import EngineError
from ownyard.runner import (
    ChangeSummary,
    PulumiStackRunner,
    _Changes,
    failure_from_pulumi,
    resource_lines,
)
from ownyard.stack import StackInputs


def pre(op: OpType, type_: str, name: str) -> EngineEvent:
    urn = f"urn:pulumi:myapp::ownyard::{type_}::{name}"
    meta = StepEventMetadata(op=op, urn=urn, type=type_, provider="")
    return EngineEvent(sequence=1, timestamp=1, resource_pre_event=ResourcePreEvent(meta))


def test_changes_count_real_resources_and_skip_plumbing() -> None:
    lines: list[str] = []
    changes = _Changes(on_line=lines.append)
    for event in [
        pre(OpType.CREATE, "pulumi:pulumi:Stack", "ownyard-myapp"),
        pre(OpType.CREATE, "pulumi:providers:aws", "aws"),
        pre(OpType.CREATE, "aws:ecr/repository:Repository", "web"),
        pre(OpType.CREATE, "aws:rds/instance:Instance", "main"),
        pre(OpType.UPDATE, "aws:ecs/expressGatewayService:ExpressGatewayService", "svc"),
        pre(OpType.REPLACE, "aws:iam/role:Role", "exec"),
        pre(OpType.CREATE_REPLACEMENT, "aws:iam/role:Role", "exec"),
        pre(OpType.DELETE_REPLACED, "aws:iam/role:Role", "exec"),
        pre(OpType.DELETE, "aws:budgets/budget:Budget", "b"),
        pre(OpType.SAME, "aws:logs/logGroup:LogGroup", "logs"),
    ]:
        changes.on_event(event)
    assert changes.summary() == ChangeSummary(creates=2, updates=2, deletes=1)
    assert changes.preview().resources == [
        "create aws:ecr/repository:Repository web",
        "create aws:rds/instance:Instance main",
        "update aws:ecs/expressGatewayService:ExpressGatewayService svc",
        "replace aws:iam/role:Role exec",
        "delete aws:budgets/budget:Budget b",
    ]
    assert lines[0] == "creating aws:ecr/repository:Repository web"
    assert len(lines) == 5


def test_changes_ignore_events_that_are_not_resource_steps() -> None:
    changes = _Changes()
    changes.on_event(EngineEvent(sequence=1, timestamp=1))
    assert changes.summary() == ChangeSummary()


# failure_from_pulumi


def test_no_default_vpc_marker_becomes_its_own_code() -> None:
    text = (
        "python inline source runtime error: NoDefaultVpcError: no_default_vpc: found 0 default "
        "subnet(s). Create a default VPC with `aws ec2 create-default-vpc`.\nTraceback ..."
    )
    err = failure_from_pulumi(RuntimeError(text))
    assert err.code == "no_default_vpc"
    assert err.message.startswith("found 0 default subnet(s)")
    assert "create-default-vpc" in err.message


@pytest.mark.parametrize(
    "text",
    [
        "error: no valid credential sources for the provider",
        "operation error STS: GetCallerIdentity, api error ExpiredToken: expired",
        "failed to refresh cached credentials",
    ],
)
def test_credential_failures_in_pulumi_output(text: str) -> None:
    err = failure_from_pulumi(RuntimeError(text))
    assert err.code == "no_credentials"
    assert "aws sso login" in err.message


def test_a_lock_error_explains_the_stale_lock() -> None:
    class ConcurrentUpdateError(Exception):
        pass

    err = failure_from_pulumi(ConcurrentUpdateError("the stack is currently locked by 1 lock(s)"))
    assert err.code == "deploy_failed"
    assert ".pulumi/locks/" in err.details[0]


def test_generic_failures_keep_the_error_lines() -> None:
    text = "\n".join(
        [
            "Diagnostics:",
            "  aws:rds:Instance (main):",
            "    error: creating RDS DB Instance: InvalidParameterValue: bad class",
            "    info: something",
            "  pulumi:pulumi:Stack (x):",
            "    error: update failed",
        ]
    )
    err = failure_from_pulumi(RuntimeError(text))
    assert err.code == "deploy_failed"
    assert err.details == [
        "error: creating RDS DB Instance: InvalidParameterValue: bad class",
        "error: update failed",
    ]


def test_engine_errors_pass_through_unchanged() -> None:
    original = EngineError("no_default_vpc", "x", ["y"])
    assert failure_from_pulumi(original) is original


def test_long_lines_are_clipped() -> None:
    err = failure_from_pulumi(RuntimeError("error: " + "x" * 2000))
    assert len(err.details[0]) <= 400


# the Pulumi CLI must exist


def no_pulumi(name: str) -> None:
    assert name == "pulumi"
    return None


def test_a_missing_pulumi_cli_is_a_deploy_failure_with_an_install_hint() -> None:
    runner = PulumiStackRunner(make_project(), state_info(), which=no_pulumi)
    inputs = StackInputs(make_project(), "base")
    calls: list[Any] = [
        lambda: runner.preview(inputs),
        lambda: runner.up(inputs, lambda _: None),
        lambda: runner.destroy(lambda _: None),
        lambda: runner.outputs(),
        lambda: runner.resources(),
        lambda: runner.remove(),
    ]
    for call in calls:
        with pytest.raises(EngineError) as raised:
            call()
        assert raised.value.code == "deploy_failed"
        assert "pulumi.com/docs/install" in raised.value.details[0]


def test_outputs_without_state_is_none_even_without_the_cli() -> None:
    assert PulumiStackRunner(make_project(), None, which=no_pulumi).outputs() is None


def test_resources_without_state_is_empty_even_without_the_cli() -> None:
    assert PulumiStackRunner(make_project(), None, which=no_pulumi).resources() == []


def test_resource_lines_skip_the_stack_and_providers() -> None:
    deployment = [
        {
            "urn": "urn:pulumi:myapp::ownyard::pulumi:pulumi:Stack::ownyard-myapp",
            "type": "pulumi:pulumi:Stack",
        },
        {
            "urn": "urn:pulumi:myapp::ownyard::pulumi:providers:aws::aws",
            "type": "pulumi:providers:aws",
        },
        {
            "urn": "urn:pulumi:myapp::ownyard::aws:ecr/repository:Repository::web",
            "type": "aws:ecr/repository:Repository",
        },
        {
            "urn": "urn:pulumi:myapp::ownyard::aws:rds/instance:Instance::main",
            "type": "aws:rds/instance:Instance",
        },
        {"urn": "x"},
    ]
    assert resource_lines(deployment) == [
        "aws:ecr/repository:Repository web",
        "aws:rds/instance:Instance main",
    ]


def test_state_less_runner_refuses_to_deploy() -> None:
    runner = PulumiStackRunner(make_project(), None, which=lambda _: "/bin/pulumi")
    with pytest.raises(EngineError) as raised:
        runner.up(StackInputs(make_project(), "base"), lambda _: None)
    assert raised.value.code == "deploy_failed"


def _grpc_verbosity_after_importing_the_runner(env: dict[str, str]) -> str:
    """Import the runner in a clean interpreter and report the variable as pulumi would see it."""
    code = (
        "import os, sys\n"
        "import ownyard.runner\n"
        "assert 'pulumi' in sys.modules\n"
        "print(os.environ.get('GRPC_VERBOSITY'))\n"
    )
    clean = {k: v for k, v in os.environ.items() if k != "GRPC_VERBOSITY"}
    done = subprocess.run(
        [sys.executable, "-c", code], env={**clean, **env}, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_grpc_is_quiet_before_pulumi_is_imported() -> None:
    probe = (
        "import os, sys\n"
        "import builtins\n"
        "seen = []\n"
        "real = builtins.__import__\n"
        "def spy(name, *a, **k):\n"
        "    if name.split('.')[0] in ('pulumi', 'grpc') and not seen:\n"
        "        seen.append(os.environ.get('GRPC_VERBOSITY'))\n"
        "    return real(name, *a, **k)\n"
        "builtins.__import__ = spy\n"
        "import ownyard.runner\n"
        "print(seen[0])\n"
    )
    clean = {k: v for k, v in os.environ.items() if k != "GRPC_VERBOSITY"}
    done = subprocess.run([sys.executable, "-c", probe], env=clean, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ERROR"


def test_grpc_verbosity_defaults_to_error() -> None:
    assert _grpc_verbosity_after_importing_the_runner({}) == "ERROR"


def test_grpc_verbosity_set_by_the_user_is_kept() -> None:
    assert _grpc_verbosity_after_importing_the_runner({"GRPC_VERBOSITY": "DEBUG"}) == "DEBUG"
