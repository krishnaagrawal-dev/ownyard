"""Fakes shared by the engine, bootstrap and build tests. Nothing here touches the network."""

import os
import secrets
import string
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import botocore.session
from botocore import UNSIGNED
from botocore.config import Config
from botocore.stub import Stubber

from ownyard.bootstrap import AwsClients, StateInfo
from ownyard.build import CommandResult
from ownyard.engine_api import CostEstimate, CostItem
from ownyard.project import Project
from ownyard.runner import ChangeSummary, PreviewSummary
from ownyard.stack import StackInputs

# Credential-shaped values are built at run time so no complete one exists in the source.
_ALNUM = string.ascii_letters + string.digits


def _mixed(length: int, alphabet: str = _ALNUM) -> str:
    """Random text with at least one lower case letter, upper case letter and digit.

    It starts and ends with an alphanumeric, so it is one whole token wherever it is placed.
    """
    while True:
        value = "".join(secrets.choice(alphabet) for _ in range(length))
        if (
            value[0] in _ALNUM
            and value[-1] in _ALNUM
            and any(c.islower() for c in value)
            and any(c.isupper() for c in value)
            and any(c.isdigit() for c in value)
        ):
            return value


def make_id_value() -> str:
    """The shape of an access key id: a 4 letter prefix and 16 upper case letters or digits."""
    return (
        "AK"
        + "IA"
        + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(16))
    )


def make_long_value() -> str:
    """40 characters of base64 text, the shape of a secret access key."""
    return _mixed(40, _ALNUM + "+/")


def make_token_value() -> str:
    """A long base64 token, the shape of a session token."""
    return _mixed(180, _ALNUM + "+/")


def make_phrase() -> str:
    return _mixed(20)


def make_dotted() -> str:
    """Three dot-separated lower case segments, the shape of a bearer token."""
    return ".".join(
        "".join(secrets.choice(string.ascii_lowercase) for _ in range(8)) for _ in range(3)
    )


REGION = "us-east-1"
ACCOUNT = "123456789012"
IDENTITY = f"arn:aws:iam::{ACCOUNT}:user/dev"
BUCKET = f"ownyard-state-{ACCOUNT}-{REGION}"
KEY_ARN = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/1234abcd-12ab-34cd-56ef-1234567890ab"
REPO_URL = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/ownyard-myapp-web"
IMAGE = f"{REPO_URL}:abcdef012345"
SECRET_ARN = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:ownyard/myapp/STRIPE_KEY-AbCdEf"
SERVICE_ARN = f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/cluster/ownyard-myapp-web"
VERSION_ID = "11111111-2222-3333-4444-555555555555"
NOW = datetime(2026, 12, 22, 10, 15, 0, tzinfo=UTC)
ESTIMATE = CostEstimate(items=[CostItem("Fargate", 9.0, "1 task")], total_usd=9.0)


def make_project(*, database: bool = True, secrets: tuple[str, ...] = ()) -> Project:
    data: dict[str, Any] = {
        "name": "myapp",
        "region": REGION,
        "service": {"web": {"port": 8000, "secrets": list(secrets)}},
    }
    if database:
        data["database"] = {"main": {}}
    return Project.model_validate(data)


BASE_OUTPUTS: dict[str, Any] = {
    "ecr_repository_url": REPO_URL,
    "log_group": "ownyard-myapp-web",
    "url": None,
    "service_arn": None,
    "service_name": None,
    "cluster": None,
    "database_endpoint": None,
    "database_identifier": None,
}
DB_OUTPUTS: dict[str, Any] = {
    **BASE_OUTPUTS,
    "database_endpoint": "db.example.rds.amazonaws.com:5432",
    "database_identifier": "ownyard-myapp-main",
}
FULL_OUTPUTS: dict[str, Any] = {
    **DB_OUTPUTS,
    "url": "https://myapp.example.com",
    "service_arn": SERVICE_ARN,
    "service_name": "ownyard-myapp-web",
    "cluster": "ownyard-myapp-cluster",
}


BASE_RESOURCES = [
    "aws:ecr/repository:Repository ownyard-myapp-web",
    "aws:cloudwatch/logGroup:LogGroup ownyard-myapp-web",
]
DB_RESOURCES = [
    *BASE_RESOURCES,
    "aws:ec2/securityGroup:SecurityGroup ownyard-myapp-db",
    "aws:rds/instance:Instance ownyard-myapp-main",
    "aws:secretsmanager/secret:Secret ownyard/myapp/database-main",
]


class FakeRunner:
    """A stack that moves between states as `up` and `destroy` are called.

    `calls` holds (method, mode, flags) for every call, in order.
    """

    def __init__(
        self,
        stack: dict[str, Any] | None = None,
        *,
        deletes: dict[str, int] | None = None,
        fail: dict[tuple[str, str | None], Exception] | None = None,
        preview: PreviewSummary | None = None,
        outputs_by_mode: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.stack = stack
        self.calls: list[tuple[str, str | None, dict[str, Any]]] = []
        self._deletes = deletes or {}
        self.fail = fail or {}
        self._preview = preview or PreviewSummary(
            3, 1, 0, ["create aws:ecr/repository:Repository ownyard-myapp-web"]
        )
        self.resource_lines = {
            "base": BASE_RESOURCES,
            "database_only": DB_RESOURCES,
            "full": [*DB_RESOURCES, "aws:ecs/service:Service ownyard-myapp-web"],
        }
        self.mode: str | None = None
        self._outputs_by_mode = outputs_by_mode or {
            "base": BASE_OUTPUTS,
            "database_only": DB_OUTPUTS,
            "full": FULL_OUTPUTS,
        }

    def sequence(self) -> list[tuple[str, str | None]]:
        return [(method, mode) for method, mode, _ in self.calls]

    def _record(self, method: str, mode: str | None, flags: dict[str, Any]) -> None:
        self.calls.append((method, mode, flags))
        if (method, mode) in self.fail:
            raise self.fail[(method, mode)]

    def preview(self, inputs: StackInputs) -> PreviewSummary:
        self._record(
            "preview",
            inputs.mode,
            {"image": inputs.image_uri, "secret_arns": dict(inputs.secret_arns)},
        )
        return self._preview

    def up(self, inputs: StackInputs, on_event: Callable[[str], None]) -> ChangeSummary:
        flags = {
            "image": inputs.image_uri,
            "secret_arns": dict(inputs.secret_arns),
            "protection": inputs.database_deletion_protection,
            "snapshot": inputs.database_final_snapshot_id,
        }
        self._record("up", inputs.mode, flags)
        on_event(f"updating the {inputs.mode} stack")
        self.stack = self._outputs_by_mode[inputs.mode]
        self.mode = inputs.mode
        return ChangeSummary(deletes=self._deletes.get(inputs.mode, 0))

    def destroy(self, on_event: Callable[[str], None]) -> ChangeSummary:
        self._record("destroy", None, {})
        on_event("destroying")
        self.stack = {}
        return ChangeSummary(deletes=self._deletes.get("destroy", 0))

    def outputs(self) -> dict[str, Any] | None:
        self._record("outputs", None, {})
        return self.stack

    def resources(self) -> list[str]:
        self._record("resources", None, {})
        return list(self.resource_lines.get(self.mode or "", []))

    def remove(self) -> None:
        self._record("remove", None, {})
        self.stack = None


class FakeRunnerFactory:
    """Hands out one runner and remembers the state each call was given."""

    def __init__(self, runner: FakeRunner) -> None:
        self.runner = runner
        self.states: list[StateInfo | None] = []

    def __call__(self, project: Project, state: StateInfo | None) -> FakeRunner:
        self.states.append(state)
        return self.runner


class FakeBuild:
    def __init__(self, image: str = IMAGE, error: Exception | None = None) -> None:
        self.image = image
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        kwargs["on_event"]("Building the image")
        if self.error is not None:
            raise self.error
        return self.image


class FakeCommands:
    """A command runner for build tests: records every call and answers from a script."""

    def __init__(self, script: dict[str, CommandResult] | None = None) -> None:
        self.calls: list[tuple[list[str], bytes | None]] = []
        self.envs: list[Mapping[str, str] | None] = []
        self.streamed: list[bool] = []
        self._script = script or {}

    def __call__(
        self,
        args: Any,
        stdin: bytes | None = None,
        env: Mapping[str, str] | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> CommandResult:
        args = list(args)
        self.calls.append((args, stdin))
        self.envs.append(env)
        self.streamed.append(on_line is not None)
        key = " ".join(args[:3])
        for prefix, result in self._script.items():
            if key.startswith(prefix):
                if on_line is not None:
                    for line in (result.stdout + "\n" + result.stderr).splitlines():
                        if line.strip():
                            on_line(line)
                return result
        return CommandResult(0, "", "")


class StubbedAws:
    """boto3 clients that answer only from queued Stubber responses, never from AWS."""

    def __init__(self, region: str = REGION) -> None:
        self.region = region
        self._stubbers: dict[str, Stubber] = {}
        self._clients: dict[str, Any] = {}
        self.clients = AwsClients(region, make=self._client)

    def _client(self, service: str) -> Any:
        if service not in self._clients:
            session = botocore.session.Session()
            session.set_config_variable("config_file", os.devnull)
            session.set_config_variable("credentials_file", os.devnull)
            client = session.create_client(
                service, region_name=self.region, config=Config(signature_version=UNSIGNED)
            )
            stubber = Stubber(client)
            stubber.activate()
            self._clients[service] = client
            self._stubbers[service] = stubber
        return self._clients[service]

    def stub(self, service: str) -> Stubber:
        self._client(service)
        return self._stubbers[service]

    def factory(self, region: str) -> AwsClients:
        assert region == self.region
        return self.clients

    def assert_all_used(self) -> None:
        for stubber in self._stubbers.values():
            stubber.assert_no_pending_responses()


def queue_caller_identity(aws: StubbedAws) -> None:
    aws.stub("sts").add_response("get_caller_identity", {"Account": ACCOUNT, "Arn": IDENTITY})


def queue_state_present(aws: StubbedAws) -> None:
    """What `find_state` reads when both the bucket and the key exist."""
    queue_caller_identity(aws)
    aws.stub("s3").add_response("head_bucket", {}, {"Bucket": BUCKET})
    aws.stub("kms").add_response(
        "describe_key", {"KeyMetadata": {"KeyId": "k", "Arn": KEY_ARN, "KeyState": "Enabled"}}
    )


def queue_state_missing(aws: StubbedAws) -> None:
    """What `find_state` reads when there is no bucket."""
    queue_caller_identity(aws)
    aws.stub("s3").add_client_error("head_bucket", "404", http_status_code=404)


def queue_bucket_settings(aws: StubbedAws) -> None:
    s3 = aws.stub("s3")
    s3.add_response("put_bucket_versioning", {})
    s3.add_response("put_bucket_encryption", {})
    s3.add_response("put_public_access_block", {})


def queue_ensure_existing(aws: StubbedAws) -> None:
    """What `ensure_state` does when the bucket and key already exist."""
    queue_caller_identity(aws)
    aws.stub("s3").add_response("head_bucket", {}, {"Bucket": BUCKET})
    queue_bucket_settings(aws)
    aws.stub("kms").add_response(
        "describe_key", {"KeyMetadata": {"KeyId": "k", "Arn": KEY_ARN, "KeyState": "Enabled"}}
    )


def queue_secret(
    aws: StubbedAws, status: str, name: str = "STRIPE_KEY", arn: str = SECRET_ARN
) -> None:
    """One DescribeSecret answer: status is ready, no_value, deleted or missing."""
    sm = aws.stub("secretsmanager")
    secret_id = f"ownyard/myapp/{name}"
    if status == "missing":
        sm.add_client_error(
            "describe_secret", "ResourceNotFoundException", expected_params={"SecretId": secret_id}
        )
        return
    response: dict[str, Any] = {
        "ARN": arn,
        "Name": secret_id,
        "VersionIdsToStages": {VERSION_ID: ["AWSCURRENT"]}
        if status in ("ready", "deleted")
        else {},
    }
    if status == "deleted":
        response["DeletedDate"] = NOW
    sm.add_response("describe_secret", response, {"SecretId": secret_id})


def state_info() -> StateInfo:
    return StateInfo(ACCOUNT, REGION, BUCKET, KEY_ARN)
