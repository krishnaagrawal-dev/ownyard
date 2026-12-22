"""Security properties of the stack: database, network rules, tags, IAM."""

from __future__ import annotations

import json
from typing import Any

import pytest

from ownyard.stack.postgres import connection_url
from stack_mocks import (
    ATTACHMENT_TYPE,
    MOCK_VALUE,
    PROVIDER_TYPE,
    RDS_TYPE,
    ROLE_POLICY_TYPE,
    ROLE_TYPE,
    RULE_TYPE,
    SECRET_VERSION_TYPE,
    SG_TYPE,
    Deployed,
    deploy,
    inputs,
    is_secret,
    make_project,
    plain,
    secret_arn,
    strings,
)

# --- database ----------------------------------------------------------------------------


def test_database_is_private_encrypted_and_backed_up() -> None:
    db = deploy(inputs("full")).one(RDS_TYPE).inputs
    assert db["publiclyAccessible"] is False
    assert db["storageEncrypted"] is True
    assert db["backupRetentionPeriod"] == 7
    assert db["multiAz"] is False
    assert db["engine"] == "postgres"


def test_database_takes_engine_version_class_and_storage_from_the_project() -> None:
    db = deploy(inputs("database_only")).one(RDS_TYPE).inputs
    assert db["engineVersion"] == "16.4"
    assert db["instanceClass"] == "db.t4g.small"
    assert db["allocatedStorage"] == 50
    assert db["identifier"] == "ownyard-myapp-main"


@pytest.mark.parametrize("mode", ["database_only", "full"])
@pytest.mark.parametrize("protection", [True, False])
def test_deletion_protection_follows_the_stack_input(mode: Any, protection: bool) -> None:
    d = deploy(inputs(mode, database_deletion_protection=protection))
    assert d.one(RDS_TYPE).inputs["deletionProtection"] is protection


def test_deletion_protection_is_on_by_default() -> None:
    assert deploy(inputs("database_only")).one(RDS_TYPE).inputs["deletionProtection"] is True


def test_no_final_snapshot_id_skips_the_snapshot() -> None:
    db = deploy(inputs("database_only")).one(RDS_TYPE).inputs
    assert db["skipFinalSnapshot"] is True
    assert "finalSnapshotIdentifier" not in db


def test_a_final_snapshot_id_takes_a_snapshot_with_that_name() -> None:
    snapshot = "ownyard-myapp-main-final-20261222101500"
    d = deploy(inputs("database_only", database_final_snapshot_id=snapshot))
    db = d.one(RDS_TYPE).inputs
    assert db["skipFinalSnapshot"] is False
    assert db["finalSnapshotIdentifier"] == snapshot


def test_database_uses_its_own_security_group_only() -> None:
    d = deploy(inputs("database_only"))
    assert d.one(RDS_TYPE).inputs["vpcSecurityGroupIds"] == ["database-security-group-id"]


def test_master_password_is_a_secret_everywhere_it_appears() -> None:
    d = deploy(inputs("full"))
    db = d.one(RDS_TYPE).inputs
    assert is_secret(db["password"])
    assert plain(db["password"]) == MOCK_VALUE
    url = d.one(SECRET_VERSION_TYPE).inputs["secretString"]
    assert is_secret(url)
    assert MOCK_VALUE in plain(url)
    # nowhere else: not in another resource, and not in an exported output
    for resource in d.resources:
        if resource.typ in (RDS_TYPE, SECRET_VERSION_TYPE):
            continue
        assert not any(MOCK_VALUE in s for s in strings(resource.inputs)), resource.name
    assert not any(MOCK_VALUE in s for s in strings(d.outputs))


def test_password_is_alphanumeric_so_it_needs_no_url_encoding() -> None:
    d = deploy(inputs("database_only"))
    generated = d.one("random:index/randomPassword:RandomPassword").inputs
    assert generated["special"] is False
    assert generated["length"] >= 32


def test_connection_url_encodes_the_password() -> None:
    reserved = "".join(["@", "/", ":", "#", "?"])  # built at run time on purpose
    url = connection_url("app", f"x{reserved}y", "db.example.com", 5432, "app")
    assert url == "postgresql://app:x%40%2F%3A%23%3Fy@db.example.com:5432/app?sslmode=require"


def test_connection_url_secret_holds_the_full_url() -> None:
    d = deploy(inputs("database_only"))
    url = plain(d.one(SECRET_VERSION_TYPE).inputs["secretString"])
    assert url.startswith(f"postgresql://app:{MOCK_VALUE}@ownyard-myapp-main.")
    assert url.endswith(":5432/app?sslmode=require")


# --- security groups ---------------------------------------------------------------------


def test_database_ingress_allows_5432_only_from_the_service_security_group() -> None:
    d = deploy(inputs("full"))
    rule = d.one(RULE_TYPE).inputs
    assert rule["securityGroupId"] == "database-security-group-id"
    assert rule["referencedSecurityGroupId"] == "service-security-group-id"
    assert (rule["ipProtocol"], rule["fromPort"], rule["toPort"]) == ("tcp", 5432, 5432)
    assert not {"cidrIpv4", "cidrIpv6", "prefixListId"} & set(rule)


def test_database_security_group_has_no_inline_rules() -> None:
    sg = deploy(inputs("full")).named(SG_TYPE, "database-security-group").inputs
    assert "ingress" not in sg
    assert "egress" not in sg


@pytest.mark.parametrize("mode", ["base", "database_only"])
def test_no_ingress_rule_before_full(mode: Any) -> None:
    assert deploy(inputs(mode)).of_type(RULE_TYPE) == []


def test_service_security_group_has_no_ingress() -> None:
    sg = deploy(inputs("full")).named(SG_TYPE, "service-security-group").inputs
    assert "ingress" not in sg
    assert len(sg["egress"]) == 1


def test_both_security_groups_are_in_the_default_vpc() -> None:
    d = deploy(inputs("full"))
    for sg in d.of_type(SG_TYPE):
        assert sg.inputs["vpcId"] == "vpc-default"


# --- tags and provider -------------------------------------------------------------------


def _provider_ref(d: Deployed) -> str:
    provider = d.one(PROVIDER_TYPE)
    return f"{provider.name}-id"


@pytest.mark.parametrize("mode", ["base", "database_only", "full"])
def test_provider_carries_the_tags_and_the_region(mode: Any) -> None:
    p = deploy(inputs(mode, make_project(region="eu-west-2"))).one(PROVIDER_TYPE).inputs
    assert json.loads(p["defaultTags"]) == {
        "tags": {"ownyard:project": "myapp", "ownyard:managed": "true"}
    }
    assert p["region"] == "eu-west-2"


@pytest.mark.parametrize("mode", ["base", "database_only", "full"])
def test_every_aws_resource_and_lookup_uses_the_explicit_provider(mode: Any) -> None:
    d = deploy(inputs(mode, make_project(budget=True)))
    ref = _provider_ref(d)
    others = [r for r in d.aws_resources if r.typ != PROVIDER_TYPE]
    assert others
    for resource in others:
        assert resource.provider.endswith(f"::{ref}"), f"{resource.typ} {resource.name}"
        assert "pulumi:providers:aws::aws::" in resource.provider
    if mode != "base":
        assert len(d.calls) == (2 if mode == "database_only" else 4)
        for call in d.calls:
            assert call.provider.endswith(f"::{ref}"), call.token


@pytest.mark.parametrize("mode", ["base", "database_only", "full"])
def test_no_resource_overrides_the_project_tags(mode: Any) -> None:
    d = deploy(inputs(mode, make_project(budget=True)))
    for resource in d.aws_resources:
        tags = resource.inputs.get("tags")
        if tags:
            assert tags.get("ownyard:project") == "myapp", resource.name
            assert tags.get("ownyard:managed") == "true", resource.name


# --- IAM ---------------------------------------------------------------------------------


def _trust(role: Any) -> list[dict[str, Any]]:
    doc = json.loads(role.inputs["assumeRolePolicy"])
    assert doc["Version"] == "2012-10-17"
    return doc["Statement"]  # type: ignore[no-any-return]


def _attached(d: Deployed, role_name: str) -> list[str]:
    return [
        a.inputs["policyArn"] for a in d.of_type(ATTACHMENT_TYPE) if a.inputs["role"] == role_name
    ]


def test_execution_role_trusts_ecs_tasks_and_has_the_managed_policy() -> None:
    d = deploy(inputs("full"))
    role = d.named(ROLE_TYPE, "execution-role")
    assert _trust(role) == [
        {
            "Effect": "Allow",
            "Principal": {"Service": "ecs-tasks.amazonaws.com"},
            "Action": "sts:AssumeRole",
            "Condition": TASKS_CONDITION,
        }
    ]
    assert _attached(d, "ownyard-myapp-exec") == [
        "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
    ]


def test_infrastructure_role_trusts_ecs_and_has_the_managed_policy() -> None:
    d = deploy(inputs("full"))
    role = d.named(ROLE_TYPE, "infrastructure-role")
    assert _trust(role) == [
        {
            "Effect": "Allow",
            "Principal": {"Service": "ecs.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }
    ]
    assert _attached(d, "ownyard-myapp-infra") == [
        "arn:aws:iam::aws:policy/service-role/AmazonECSInfrastructureRoleforExpressGatewayServices"
    ]


def test_task_role_has_no_policies() -> None:
    d = deploy(inputs("full"))
    role = d.named(ROLE_TYPE, "task-role")
    assert _trust(role)[0]["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert not {"inlinePolicies", "managedPolicyArns"} & set(role.inputs)
    assert _attached(d, "ownyard-myapp-task") == []
    assert all(p.inputs["role"] != "ownyard-myapp-task" for p in d.of_type(ROLE_POLICY_TYPE))


def test_roles_carry_no_inline_or_managed_policies_of_their_own() -> None:
    for role in deploy(inputs("full")).of_type(ROLE_TYPE):
        assert not {"inlinePolicies", "managedPolicyArns"} & set(role.inputs), role.name


def test_execution_inline_policy_lists_exactly_this_projects_secret_arns() -> None:
    d = deploy(inputs("full"))
    (policy,) = d.of_type(ROLE_POLICY_TYPE)
    assert policy.inputs["role"] == "ownyard-myapp-exec"
    doc = json.loads(policy.inputs["policy"])
    (statement,) = doc["Statement"]
    assert statement["Effect"] == "Allow"
    assert statement["Action"] == ["secretsmanager:GetSecretValue"]
    assert sorted(statement["Resource"]) == sorted(
        [
            secret_arn("ownyard/myapp/STRIPE_KEY"),
            secret_arn("ownyard/myapp/SENTRY_DSN"),
            secret_arn("ownyard/myapp/database-main"),
        ]
    )
    assert "*" not in policy.inputs["policy"]


def test_inline_policy_has_no_database_secret_without_a_database() -> None:
    d = deploy(inputs("full", make_project(database=False)))
    (policy,) = d.of_type(ROLE_POLICY_TYPE)
    resources = json.loads(policy.inputs["policy"])["Statement"][0]["Resource"]
    assert sorted(resources) == sorted(
        [secret_arn("ownyard/myapp/STRIPE_KEY"), secret_arn("ownyard/myapp/SENTRY_DSN")]
    )


def test_inline_policy_lists_the_passed_in_arns_plus_the_database_secret() -> None:
    mine = {
        "STRIPE_KEY": secret_arn("ownyard/myapp/STRIPE_KEY").replace("AbCdEf", "q1w2e3"),
        "SENTRY_DSN": secret_arn("ownyard/myapp/SENTRY_DSN").replace("AbCdEf", "r4t5y6"),
    }
    d = deploy(inputs("full", secret_arns=mine))
    (policy,) = d.of_type(ROLE_POLICY_TYPE)
    resources = json.loads(policy.inputs["policy"])["Statement"][0]["Resource"]
    db_url = secret_arn("ownyard/myapp/database-main")
    assert sorted(resources) == sorted([*mine.values(), db_url])


def test_a_different_project_gets_a_different_policy() -> None:
    d = deploy(inputs("full", make_project(name="other", secrets=["ONLY_ONE"], database=False)))
    (policy,) = d.of_type(ROLE_POLICY_TYPE)
    assert json.loads(policy.inputs["policy"])["Statement"][0]["Resource"] == [
        secret_arn("ownyard/other/ONLY_ONE")
    ]


@pytest.mark.parametrize("mode", ["base", "database_only"])
def test_no_roles_before_full(mode: Any) -> None:
    assert deploy(inputs(mode)).of_type(ROLE_TYPE) == []


# --- confused-deputy conditions ----------------------------------------------------------

TASKS_CONDITION = {
    "StringEquals": {"aws:SourceAccount": "111122223333"},
    "ArnLike": {"aws:SourceArn": "arn:aws:ecs:us-east-1:111122223333:*"},
}


@pytest.mark.parametrize("role", ["execution-role", "task-role"])
def test_ecs_tasks_roles_carry_the_confused_deputy_conditions(role: str) -> None:
    (statement,) = _trust(deploy(inputs("full")).named(ROLE_TYPE, role))
    assert statement["Condition"] == TASKS_CONDITION


def test_infrastructure_role_has_no_conditions() -> None:
    (statement,) = _trust(deploy(inputs("full")).named(ROLE_TYPE, "infrastructure-role"))
    assert "Condition" not in statement


def test_conditions_follow_the_project_region_and_the_partition() -> None:
    d = deploy(inputs("full", make_project(region="cn-north-1")), partition="aws-cn")
    (statement,) = _trust(d.named(ROLE_TYPE, "execution-role"))
    assert statement["Condition"]["ArnLike"] == {
        "aws:SourceArn": "arn:aws-cn:ecs:cn-north-1:111122223333:*"
    }
    assert _attached(d, "ownyard-myapp-exec") == [
        "arn:aws-cn:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
    ]
    assert _attached(d, "ownyard-myapp-infra") == [
        "arn:aws-cn:iam::aws:policy/service-role/"
        "AmazonECSInfrastructureRoleforExpressGatewayServices"
    ]
