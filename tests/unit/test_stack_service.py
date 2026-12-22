"""The service, repository, logs, secrets and budget, plus names and network lookups."""

from __future__ import annotations

import itertools
import json
from types import SimpleNamespace
from typing import Any

import pytest

from ownyard.project import Project
from ownyard.stack import naming, network, web
from stack_mocks import (
    BUDGET_TYPE,
    CLUSTER_TYPE,
    EXPRESS_TYPE,
    ROLE_POLICY_TYPE,
    SECRET_TYPE,
    SECRET_VERSION_TYPE,
    SG_TYPE,
    deploy,
    inputs,
    make_project,
    secret_arn,
)

IMAGE = "111122223333.dkr.ecr.us-east-1.amazonaws.com/x:abc"


# --- express service ---------------------------------------------------------------------


def test_express_service_takes_its_settings_from_the_project() -> None:
    svc = deploy(inputs("full", image_uri=IMAGE)).one(EXPRESS_TYPE).inputs
    container = svc["primaryContainer"]
    assert container["image"] == IMAGE
    assert container["containerPort"] == 8080
    assert container["environments"] == [{"name": "LOG_LEVEL", "value": "info"}]
    assert svc["cpu"] == "512"
    assert svc["memory"] == "1024"
    assert svc["healthCheckPath"] == "/healthz"
    assert svc["serviceName"] == "ownyard-myapp-web"
    assert svc["scalingTargets"] == [
        {
            "minTaskCount": 2,
            "maxTaskCount": 5,
            "autoScalingMetric": "AVERAGE_CPU",
            "autoScalingTargetValue": 60,
        }
    ]
    assert svc["waitForSteadyState"] is True


def test_express_service_passes_secrets_by_arn_including_the_database_url() -> None:
    container = deploy(inputs("full")).one(EXPRESS_TYPE).inputs["primaryContainer"]
    assert container["secrets"] == [
        {"name": "STRIPE_KEY", "valueFrom": secret_arn("ownyard/myapp/STRIPE_KEY")},
        {"name": "SENTRY_DSN", "valueFrom": secret_arn("ownyard/myapp/SENTRY_DSN")},
        {"name": "DATABASE_URL", "valueFrom": secret_arn("ownyard/myapp/database-main")},
    ]


def test_express_service_has_no_database_secret_without_a_database() -> None:
    project = make_project(database=False, secrets=["A_KEY"], env={})
    container = deploy(inputs("full", project)).one(EXPRESS_TYPE).inputs["primaryContainer"]
    assert [s["name"] for s in container["secrets"]] == ["A_KEY"]
    assert container["environments"] == []


def test_express_service_uses_the_database_env_var_name() -> None:
    raw = make_project().model_dump()
    raw["database"]["main"]["env_var"] = "PG_URL"
    d = deploy(inputs("full", Project.model_validate(raw)))
    names = [s["name"] for s in d.one(EXPRESS_TYPE).inputs["primaryContainer"]["secrets"]]
    assert names[-1] == "PG_URL"


def test_express_service_network_and_roles() -> None:
    svc = deploy(inputs("full")).one(EXPRESS_TYPE).inputs
    assert svc["networkConfigurations"] == [
        {
            "securityGroups": ["service-security-group-id"],
            "subnets": ["subnet-a", "subnet-b"],
        }
    ]
    assert svc["executionRoleArn"].endswith(":role/ownyard-myapp-exec")
    assert svc["infrastructureRoleArn"].endswith(":role/ownyard-myapp-infra")
    assert svc["taskRoleArn"].endswith(":role/ownyard-myapp-task")


def test_express_service_logs_go_to_the_project_log_group() -> None:
    container = deploy(inputs("full")).one(EXPRESS_TYPE).inputs["primaryContainer"]
    assert container["awsLogsConfigurations"] == [
        {"logGroup": "ownyard-myapp-web", "logStreamPrefix": "web"}
    ]


def test_url_prefers_the_public_path_and_adds_https() -> None:
    def path(kind: str, endpoint: str) -> Any:
        return SimpleNamespace(access_type=kind, endpoint=endpoint)

    both = [path("PRIVATE", "in.example"), path("PUBLIC", "web.on.aws")]
    assert web.public_url(both) == "https://web.on.aws"
    assert web.public_url([path("PRIVATE", "https://in.example")]) == "https://in.example"
    assert web.public_url([]) is None


# --- repository and logs -----------------------------------------------------------------


def test_repository_scans_on_push_and_can_be_force_deleted() -> None:
    repo = deploy(inputs("base")).one("aws:ecr/repository:Repository").inputs
    assert repo["name"] == "ownyard-myapp-web"
    assert repo["imageScanningConfiguration"] == {"scanOnPush": True}
    assert repo["forceDelete"] is True
    assert repo["imageTagMutability"] == "MUTABLE"


def test_lifecycle_policy_keeps_the_last_ten_images() -> None:
    policy = deploy(inputs("base")).one("aws:ecr/lifecyclePolicy:LifecyclePolicy").inputs
    (rule,) = json.loads(policy["policy"])["rules"]
    assert rule["selection"]["countType"] == "imageCountMoreThan"
    assert rule["selection"]["countNumber"] == 10
    assert rule["action"] == {"type": "expire"}


def test_log_group_keeps_logs_for_30_days() -> None:
    group = deploy(inputs("base")).one("aws:cloudwatch/logGroup:LogGroup").inputs
    assert group["name"] == "ownyard-myapp-web"
    assert group["retentionInDays"] == 30


# --- user secrets ------------------------------------------------------------------------


def test_user_secrets_are_not_stack_resources() -> None:
    d = deploy(inputs("full"))
    # the only secret and secret version in the stack are the database URL's
    (secret,) = d.of_type(SECRET_TYPE)
    assert secret.name == "database-url-secret"
    (version,) = d.of_type(SECRET_VERSION_TYPE)
    assert version.inputs["secretId"] == "database-url-secret-id"
    assert deploy(inputs("full", make_project(database=False))).of_type(SECRET_TYPE) == []


def test_the_database_secret_is_deleted_at_once_so_the_name_can_be_reused() -> None:
    (secret,) = deploy(inputs("full")).of_type(SECRET_TYPE)
    assert secret.inputs["recoveryWindowInDays"] == 0


def test_express_service_uses_the_passed_in_arns_in_project_order() -> None:
    arns = {
        "SENTRY_DSN": "arn:aws:secretsmanager:eu-west-1:999999999999:secret:custom/sentry-AAAAAA",
        "STRIPE_KEY": "arn:aws:secretsmanager:eu-west-1:999999999999:secret:custom/stripe-BBBBBB",
    }
    container = (
        deploy(inputs("full", secret_arns=arns)).one(EXPRESS_TYPE).inputs["primaryContainer"]
    )
    assert container["secrets"][:2] == [
        {"name": "STRIPE_KEY", "valueFrom": arns["STRIPE_KEY"]},
        {"name": "SENTRY_DSN", "valueFrom": arns["SENTRY_DSN"]},
    ]
    assert container["secrets"][2]["name"] == "DATABASE_URL"


# --- budget ------------------------------------------------------------------------------


def test_budget_covers_the_whole_account_and_alerts_at_80_and_100_percent() -> None:
    budget = deploy(inputs("full", make_project(budget=True))).one(BUDGET_TYPE).inputs
    assert budget["limitAmount"] == "60.00"
    assert budget["limitUnit"] == "USD"
    assert budget["timeUnit"] == "MONTHLY"
    assert budget["budgetType"] == "COST"
    assert "costFilters" not in budget  # a tag filter matches nothing until the tag is activated
    notes = budget["notifications"]
    assert sorted(n["threshold"] for n in notes) == [80, 100]
    for note in notes:
        assert note["notificationType"] == "ACTUAL"
        assert note["comparisonOperator"] == "GREATER_THAN"
        assert note["thresholdType"] == "PERCENTAGE"
        assert note["subscriberEmailAddresses"] == ["me@example.com"]


# --- network lookups ---------------------------------------------------------------------


def test_default_vpc_and_default_subnets_are_looked_up_not_created() -> None:
    d = deploy(inputs("full"))
    by_token = {c.token: c for c in d.calls}
    assert by_token["aws:ec2/getVpc:getVpc"].args["default"] is True
    subnets = by_token["aws:ec2/getSubnets:getSubnets"]
    filters = {f["name"]: f["values"] for f in subnets.args["filters"]}
    assert filters == {"vpc-id": ["vpc-default"], "default-for-az": ["true"]}
    assert not [r for r in d.resources if r.typ in ("aws:ec2/vpc:Vpc", "aws:ec2/subnet:Subnet")]
    assert {r.inputs["vpcId"] for r in d.of_type(SG_TYPE)} == {"vpc-default"}


def test_base_does_not_look_up_the_network() -> None:
    assert deploy(inputs("base")).calls == []


def test_fewer_than_two_default_subnets_is_a_no_default_vpc_error() -> None:
    with pytest.raises(network.NoDefaultVpcError, match="^no_default_vpc:"):
        network.check_subnets(["subnet-a"])
    assert network.check_subnets(["b", "a"]) == ["a", "b"]


def test_six_default_subnets_in_gives_two_out() -> None:
    assert network.SERVICE_SUBNET_COUNT == 2
    ids = [f"subnet-{c}" for c in "dbfaec"]
    assert network.check_subnets(ids) == ["subnet-a", "subnet-b"]


def test_the_subnet_choice_is_stable_for_any_input_order() -> None:
    ids = ["subnet-3", "subnet-1", "subnet-4", "subnet-2", "subnet-6", "subnet-5"]
    results = {
        tuple(network.check_subnets(list(p)))
        for p in itertools.islice(itertools.permutations(ids), 0, None, 7)
    }
    assert results == {("subnet-1", "subnet-2")}


# --- cluster -----------------------------------------------------------------------------


def test_service_runs_in_its_own_cluster() -> None:
    d = deploy(inputs("full"))
    assert d.one(CLUSTER_TYPE).inputs["name"] == "ownyard-myapp"
    assert d.one(EXPRESS_TYPE).inputs["cluster"] == "ownyard-myapp"
    assert d.outputs["cluster"] == "ownyard-myapp"


@pytest.mark.parametrize("mode", ["base", "database_only"])
def test_no_cluster_before_full(mode: Any) -> None:
    assert deploy(inputs(mode)).of_type(CLUSTER_TYPE) == []


# --- names -------------------------------------------------------------------------------


def test_every_physical_name_starts_with_the_project_prefix() -> None:
    d = deploy(inputs("full", make_project(budget=True)))
    prefix = "ownyard-myapp-"
    named = 0
    for resource in d.aws_resources:
        for key in ("name", "serviceName", "identifier"):
            value = resource.inputs.get(key)
            if value is None or resource.typ == ROLE_POLICY_TYPE:  # scoped to its role
                continue
            named += 1
            expected = "ownyard/myapp/" if resource.typ == SECRET_TYPE else prefix
            if resource.typ == CLUSTER_TYPE:
                expected = "ownyard-myapp"
            assert value.startswith(expected), (resource.typ, key, value)
    assert named >= 12


def test_truncate_is_deterministic_and_keeps_names_distinct() -> None:
    short = "ownyard-a-b"
    assert naming.truncate(short, 63) == short
    long1, long2 = "ownyard-" + "x" * 80, "ownyard-" + "x" * 79 + "y"
    cut1, cut2 = naming.truncate(long1, 64), naming.truncate(long1, 64)
    assert cut1 == cut2
    assert len(cut1) == 64
    assert naming.truncate(long2, 64) != cut1
    assert naming.truncate("a" * 10 + "-" * 70, 20).count("--") == 0


def test_rds_identifier_collapses_double_hyphens_and_stays_distinct() -> None:
    assert naming.rds_identifier("ownyard-my-app-main") == "ownyard-my-app-main"
    one, two = (
        naming.rds_identifier("ownyard-a--b-main"),
        naming.rds_identifier("ownyard-a-b-main"),
    )
    assert "--" not in one
    assert one != two
    assert len(naming.rds_identifier("x" * 100)) <= naming.RDS_IDENTIFIER_LIMIT


def test_longest_project_and_keys_stay_inside_every_limit() -> None:
    raw = make_project(name="a" * 23 + "b").model_dump()
    raw["service"] = {"w" * 14 + "x": raw["service"]["web"]}
    raw["database"] = {"d" * 14 + "e": raw["database"]["main"]}
    project = Project.model_validate(raw)
    n = naming.Names.of(project)
    assert len(n.execution_role) <= naming.IAM_ROLE_LIMIT
    assert len(n.infrastructure_role) <= naming.IAM_ROLE_LIMIT
    assert len(n.task_role) <= naming.IAM_ROLE_LIMIT
    assert len(n.database_identifier) <= naming.RDS_IDENTIFIER_LIMIT
    assert n.database_identifier == f"ownyard-{'a' * 23}b-{'d' * 14}e"
    assert n.service == f"ownyard-{'a' * 23}b-{'w' * 14}x"


def test_database_url_secret_name() -> None:
    assert naming.Names.of(make_project()).database_url_secret == "ownyard/myapp/database-main"


def test_tags_helper() -> None:
    assert naming.tags("myapp") == {"ownyard:project": "myapp", "ownyard:managed": "true"}
