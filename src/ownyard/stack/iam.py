"""The three IAM roles of the service.

Trust principals, from the Amazon ECS developer guide ("Create your first Express Mode service
using the AWS CLI", express-service-getting-started): the task execution role is assumed by
`ecs-tasks.amazonaws.com`, the infrastructure role by `ecs.amazonaws.com`. The task role is
assumed by `ecs-tasks.amazonaws.com` (task-iam-roles). The two ecs-tasks roles carry the
confused-deputy conditions that page recommends (aws:SourceAccount and aws:SourceArn).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pulumi
import pulumi_aws as aws

from ownyard.stack.naming import Names

EXECUTION_POLICY = "AmazonECSTaskExecutionRolePolicy"
INFRASTRUCTURE_POLICY = "AmazonECSInfrastructureRoleforExpressGatewayServices"


@dataclass(frozen=True)
class Account:
    partition: pulumi.Output[str]
    account_id: pulumi.Output[str]


def lookup_account(provider: aws.Provider) -> Account:
    invoke = pulumi.InvokeOutputOptions(provider=provider)
    return Account(
        partition=aws.get_partition_output(opts=invoke).partition,
        account_id=aws.get_caller_identity_output(opts=invoke).account_id,
    )


def _policy_arn(partition: str, name: str) -> str:
    return f"arn:{partition}:iam::aws:policy/service-role/{name}"


@dataclass(frozen=True)
class Roles:
    execution: aws.iam.Role
    infrastructure: aws.iam.Role
    task: aws.iam.Role
    # Policies the service must outlive on delete, or ECS leaves it stuck in DRAINING.
    attachments: tuple[pulumi.Resource, ...]


def _trust(service: str, conditions: dict[str, dict[str, str]] | None = None) -> str:
    statement: dict[str, Any] = {
        "Effect": "Allow",
        "Principal": {"Service": service},
        "Action": "sts:AssumeRole",
    }
    if conditions:
        statement["Condition"] = conditions
    return json.dumps({"Version": "2012-10-17", "Statement": [statement]})


def _tasks_trust(region: str, partition: str, account_id: str) -> str:
    return _trust(
        "ecs-tasks.amazonaws.com",
        {
            "StringEquals": {"aws:SourceAccount": account_id},
            "ArnLike": {"aws:SourceArn": f"arn:{partition}:ecs:{region}:{account_id}:*"},
        },
    )


def _read_secrets_policy(secret_arns: Sequence[str]) -> str:
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["secretsmanager:GetSecretValue"],
                    "Resource": list(secret_arns),
                }
            ],
        }
    )


def create_roles(
    names: Names,
    region: str,
    account: Account,
    secret_arns: Sequence[pulumi.Input[str]],
    opts: pulumi.ResourceOptions,
) -> Roles:
    tasks_trust = pulumi.Output.all(account.partition, account.account_id).apply(
        lambda v: _tasks_trust(region, v[0], v[1])
    )
    execution = aws.iam.Role(
        "execution-role",
        name=names.execution_role,
        assume_role_policy=tasks_trust,
        opts=opts,
    )
    attachments: list[pulumi.Resource] = [
        aws.iam.RolePolicyAttachment(
            "execution-role-managed-policy",
            role=execution.name,
            policy_arn=account.partition.apply(lambda p: _policy_arn(p, EXECUTION_POLICY)),
            opts=opts,
        )
    ]
    # An IAM policy cannot have an empty Resource list, so no secrets means no inline policy.
    if secret_arns:
        attachments.append(
            aws.iam.RolePolicy(
                "execution-role-secrets-policy",
                name="read-project-secrets",
                role=execution.name,
                policy=pulumi.Output.all(*secret_arns).apply(_read_secrets_policy),
                opts=opts,
            )
        )

    infrastructure = aws.iam.Role(
        "infrastructure-role",
        name=names.infrastructure_role,
        # No conditions: AWS does not document confused-deputy conditions for Express Mode.
        assume_role_policy=_trust("ecs.amazonaws.com"),
        opts=opts,
    )
    attachments.append(
        aws.iam.RolePolicyAttachment(
            "infrastructure-role-managed-policy",
            role=infrastructure.name,
            policy_arn=account.partition.apply(lambda p: _policy_arn(p, INFRASTRUCTURE_POLICY)),
            opts=opts,
        )
    )

    # No policies: the application has no AWS permissions of its own.
    task = aws.iam.Role(
        "task-role",
        name=names.task_role,
        assume_role_policy=tasks_trust,
        opts=opts,
    )
    return Roles(execution, infrastructure, task, tuple(attachments))
