"""Pulumi mocks for the stack tests: no network, no AWS, no Pulumi CLI."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from secrets import token_urlsafe
from typing import Any, TypeVar

import pulumi
from pulumi.runtime import MockCallArgs, MockResourceArgs, Mocks, rpc
from pulumi.runtime.stack import wait_for_rpcs

from ownyard.project import Project
from ownyard.stack import StackInputs
from ownyard.stack.program import declare

T = TypeVar("T")

ACCOUNT = "111122223333"
VPC_ID = "vpc-default"
# Six zones, deliberately unsorted: the stack must pick the first two by id.
SUBNET_IDS = ["subnet-d", "subnet-b", "subnet-f", "subnet-a", "subnet-e", "subnet-c"]
# Generated per run: what the mocked random resource returns, and what tests look for.
MOCK_VALUE = token_urlsafe(12)
PROVIDER_TYPE = "pulumi:providers:aws"
SERVICE_NAME = "web"

SECRET_TYPE = "aws:secretsmanager/secret:Secret"
SECRET_VERSION_TYPE = "aws:secretsmanager/secretVersion:SecretVersion"
SG_TYPE = "aws:ec2/securityGroup:SecurityGroup"
RULE_TYPE = "aws:vpc/securityGroupIngressRule:SecurityGroupIngressRule"
RDS_TYPE = "aws:rds/instance:Instance"
ROLE_TYPE = "aws:iam/role:Role"
ROLE_POLICY_TYPE = "aws:iam/rolePolicy:RolePolicy"
ATTACHMENT_TYPE = "aws:iam/rolePolicyAttachment:RolePolicyAttachment"
EXPRESS_TYPE = "aws:ecs/expressGatewayService:ExpressGatewayService"
BUDGET_TYPE = "aws:budgets/budget:Budget"
CLUSTER_TYPE = "aws:ecs/cluster:Cluster"
PARTITION = "aws"


def make_project(
    *,
    secrets: list[str] | None = None,
    database: bool = True,
    budget: bool = False,
    name: str = "myapp",
    region: str = "us-east-1",
    env: dict[str, str] | None = None,
) -> Project:
    data: dict[str, Any] = {
        "name": name,
        "region": region,
        "service": {
            SERVICE_NAME: {
                "port": 8080,
                "health_check_path": "/healthz",
                "cpu": 512,
                "memory": 1024,
                "min_instances": 2,
                "max_instances": 5,
                "env": env if env is not None else {"LOG_LEVEL": "info"},
                "secrets": secrets if secrets is not None else ["STRIPE_KEY", "SENTRY_DSN"],
            }
        },
    }
    if database:
        data["database"] = {
            "main": {"version": "16.4", "instance": "db.t4g.small", "storage_gb": 50}
        }
    if budget:
        data["budget"] = {"monthly_usd": 60, "alert_email": "me@example.com"}
    return Project.model_validate(data)


def inputs(mode: Any, project: Project | None = None, **kwargs: Any) -> StackInputs:
    kwargs.setdefault(
        "image_uri",
        "111122223333.dkr.ecr.us-east-1.amazonaws.com/x:abc" if mode == "full" else None,
    )
    project = project or make_project()
    secrets = next(iter(project.service.values())).secrets
    kwargs.setdefault("secret_arns", user_arns(project.name, secrets) if mode == "full" else {})
    return StackInputs(project=project, mode=mode, **kwargs)


def user_arns(project_name: str, names: list[str]) -> dict[str, str]:
    """The ARNs the engine would look up for the user's own secrets."""
    return {n: secret_arn(f"ownyard/{project_name}/{n}") for n in names}


def secret_arn(name: str) -> str:
    return f"arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:{name}-AbCdEf"


class RecordingMocks(Mocks):
    def __init__(self, subnet_ids: list[str] | None = None, partition: str = PARTITION) -> None:
        self.partition = partition
        self.subnet_ids = SUBNET_IDS if subnet_ids is None else subnet_ids
        self.resources: list[MockResourceArgs] = []
        self.calls: list[MockCallArgs] = []

    def new_resource(self, args: MockResourceArgs) -> tuple[str | None, dict[str, Any]]:
        self.resources.append(args)
        out: dict[str, Any] = dict(args.inputs)
        name = (
            args.inputs.get("name")
            or args.inputs.get("serviceName")
            or args.inputs.get("identifier")
            or args.name
        )
        arn_prefix = f"arn:aws:iam::{ACCOUNT}"
        if args.typ == SECRET_TYPE:
            out["arn"] = secret_arn(name)
        elif args.typ == ROLE_TYPE:
            out["arn"] = f"{arn_prefix}:role/{name}"
        elif args.typ == "aws:ecr/repository:Repository":
            out["repositoryUrl"] = f"{ACCOUNT}.dkr.ecr.us-east-1.amazonaws.com/{name}"
        elif args.typ == RDS_TYPE:
            out.update(
                address=f"{name}.abc.us-east-1.rds.amazonaws.com",
                port=5432,
                endpoint=f"{name}.abc.us-east-1.rds.amazonaws.com:5432",
            )
        elif args.typ == EXPRESS_TYPE:
            out.update(
                serviceArn=f"arn:aws:ecs:us-east-1:{ACCOUNT}:service/default/{name}",
                serviceName=name,
                cluster=args.inputs.get("cluster", "default"),
                ingressPaths=[
                    {"accessType": "PRIVATE", "endpoint": "internal.example"},
                    {"accessType": "PUBLIC", "endpoint": "web-ab12.ecs.us-east-1.on.aws"},
                ],
            )
        elif args.typ == "random:index/randomPassword:RandomPassword":
            out["result"] = MOCK_VALUE
        return f"{args.name}-id", out

    def call(self, args: MockCallArgs) -> tuple[dict[str, Any], list[tuple[str, str]]]:
        self.calls.append(args)
        if args.token == "aws:ec2/getVpc:getVpc":
            return {"id": VPC_ID, "default": True}, []
        if args.token == "aws:ec2/getSubnets:getSubnets":
            return {"id": "subnets", "ids": self.subnet_ids}, []
        if args.token == "aws:index/getCallerIdentity:getCallerIdentity":
            return {
                "accountId": ACCOUNT,
                "arn": f"arn:aws:iam::{ACCOUNT}:user/x",
                "id": ACCOUNT,
            }, []
        if args.token == "aws:index/getPartition:getPartition":
            return {
                "partition": self.partition,
                "id": self.partition,
                "dnsSuffix": "amazonaws.com",
            }, []
        raise AssertionError(f"unexpected invoke {args.token}")


def is_secret(value: Any) -> bool:
    """True if a recorded resource input was passed to the engine as a Pulumi secret."""
    return bool(rpc.is_rpc_secret(value))


def plain(value: Any) -> Any:
    return rpc.unwrap_rpc_secret(value)


def strings(value: Any) -> list[str]:
    """Every string anywhere in a recorded input, with secrets unwrapped."""
    value = plain(value)
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in strings(v)]
    return []


@dataclass
class Deployed:
    resources: list[MockResourceArgs]
    calls: list[MockCallArgs]
    outputs: dict[str, Any] = field(default_factory=dict)
    loop: asyncio.AbstractEventLoop | None = None

    def of_type(self, typ: str) -> list[MockResourceArgs]:
        return [r for r in self.resources if r.typ == typ]

    def one(self, typ: str) -> MockResourceArgs:
        found = self.of_type(typ)
        assert len(found) == 1, f"expected one {typ}, found {[r.name for r in found]}"
        return found[0]

    def named(self, typ: str, name: str) -> MockResourceArgs:
        return next(r for r in self.of_type(typ) if r.name == name)

    @property
    def signature(self) -> set[tuple[str, str]]:
        return {(r.typ, r.name) for r in self.resources}

    @property
    def aws_resources(self) -> list[MockResourceArgs]:
        return [r for r in self.resources if r.typ.startswith("aws:")]

    def is_secret(self, output: pulumi.Output[Any]) -> bool:
        assert self.loop is not None
        return self.loop.run_until_complete(_is_secret(output))


async def _is_secret(output: pulumi.Output[Any]) -> bool:
    await output.future()
    return await output.is_secret()


def run(
    build: Callable[[], T], subnet_ids: list[str] | None = None, partition: str = PARTITION
) -> tuple[Deployed, T]:
    """Run `build` under mocks, wait for every registration and resolve its returned outputs."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    mocks = RecordingMocks(subnet_ids, partition)
    pulumi.runtime.set_mocks(mocks, project="ownyard", stack="test", preview=False)

    async def go() -> T:
        built = build()
        await wait_for_rpcs()
        return built

    built = loop.run_until_complete(go())
    return Deployed(mocks.resources, mocks.calls, loop=loop), built


def deploy(stack_inputs: StackInputs, partition: str = PARTITION) -> Deployed:
    deployed, outs = run(lambda: declare(stack_inputs), partition=partition)
    assert deployed.loop is not None

    async def resolve(value: pulumi.Output[Any] | None) -> Any:
        return None if value is None else await value.future()

    async def resolve_all() -> dict[str, Any]:
        return {name: await resolve(value) for name, value in outs.items()}

    deployed.outputs = deployed.loop.run_until_complete(resolve_all())
    return deployed
