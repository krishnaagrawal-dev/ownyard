"""Modes, logical names, outputs and input checks of the stack program."""

from __future__ import annotations

from typing import Any

import pulumi
import pytest

from ownyard.stack import OUTPUT_NAMES, StackInputs, program
from ownyard.stack.program import declare
from stack_mocks import (
    BUDGET_TYPE,
    CLUSTER_TYPE,
    EXPRESS_TYPE,
    RDS_TYPE,
    ROLE_POLICY_TYPE,
    ROLE_TYPE,
    RULE_TYPE,
    SECRET_TYPE,
    SECRET_VERSION_TYPE,
    SG_TYPE,
    Deployed,
    deploy,
    inputs,
    make_project,
    run,
    strings,
    user_arns,
)

PROVIDER = ("pulumi:providers:aws", "aws")
BASE = {
    PROVIDER,
    ("aws:ecr/repository:Repository", "ecr-repository"),
    ("aws:ecr/lifecyclePolicy:LifecyclePolicy", "ecr-lifecycle"),
    ("aws:cloudwatch/logGroup:LogGroup", "log-group"),
}
DATABASE = {
    (SG_TYPE, "database-security-group"),
    ("random:index/randomPassword:RandomPassword", "database-password"),
    (RDS_TYPE, "database"),
    (SECRET_TYPE, "database-url-secret"),
    (SECRET_VERSION_TYPE, "database-url-secret-version"),
}
SERVICE = {
    (CLUSTER_TYPE, "ecs-cluster"),
    (SG_TYPE, "service-security-group"),
    (ROLE_TYPE, "execution-role"),
    (ROLE_TYPE, "infrastructure-role"),
    (ROLE_TYPE, "task-role"),
    ("aws:iam/rolePolicyAttachment:RolePolicyAttachment", "execution-role-managed-policy"),
    ("aws:iam/rolePolicyAttachment:RolePolicyAttachment", "infrastructure-role-managed-policy"),
    (ROLE_POLICY_TYPE, "execution-role-secrets-policy"),
    (EXPRESS_TYPE, "express-service"),
}
INGRESS_RULE = {(RULE_TYPE, "database-ingress-from-service")}
BUDGET = {(BUDGET_TYPE, "budget")}


def names(d: Deployed) -> set[tuple[str, str]]:
    return d.signature


def test_base_creates_only_the_base_set() -> None:
    assert names(deploy(inputs("base"))) == BASE


def test_base_ignores_the_database() -> None:
    with_db = deploy(inputs("base", make_project(database=True)))
    without = deploy(inputs("base", make_project(database=False)))
    assert names(with_db) == names(without) == BASE


def test_database_only_with_a_database() -> None:
    assert names(deploy(inputs("database_only"))) == BASE | DATABASE


def test_database_only_without_a_database_is_base() -> None:
    d = deploy(inputs("database_only", make_project(database=False)))
    assert names(d) == BASE


def test_full_with_a_database() -> None:
    assert names(deploy(inputs("full"))) == BASE | DATABASE | SERVICE | INGRESS_RULE


def test_full_without_a_database() -> None:
    d = deploy(inputs("full", make_project(database=False)))
    assert names(d) == BASE | SERVICE


def test_a_budget_is_part_of_every_mode() -> None:
    project = make_project(budget=True)
    assert names(deploy(inputs("base", project))) == BASE | BUDGET
    assert names(deploy(inputs("database_only", project))) == BASE | DATABASE | BUDGET
    full = names(deploy(inputs("full", project)))
    assert full == BASE | DATABASE | SERVICE | INGRESS_RULE | BUDGET


def test_the_budget_survives_the_keep_database_teardown_mode() -> None:
    """`down` without --delete-database moves full -> database_only: the alert must stay."""
    project = make_project(budget=True)
    before = deploy(inputs("full", project)).one(BUDGET_TYPE)
    after = deploy(inputs("database_only", project)).one(BUDGET_TYPE)
    assert (after.name, after.inputs) == (before.name, before.inputs)


@pytest.mark.parametrize("mode", ["base", "database_only", "full"])
def test_no_budget_in_any_mode_when_the_project_has_none(mode: Any) -> None:
    assert deploy(inputs(mode)).of_type(BUDGET_TYPE) == []


def test_full_without_secrets_has_no_inline_policy() -> None:
    d = deploy(inputs("full", make_project(secrets=[], database=False)))
    assert d.of_type(ROLE_POLICY_TYPE) == []
    assert d.of_type(SECRET_TYPE) == []


@pytest.mark.parametrize("with_database", [True, False])
def test_each_mode_contains_the_previous_one_with_identical_inputs(with_database: bool) -> None:
    """Same logical names and same inputs: moving between modes never replaces a resource."""
    project = make_project(database=with_database, budget=True)
    base, db_only, full = (deploy(inputs(m, project)) for m in ("base", "database_only", "full"))
    assert all(d.signature >= BUDGET for d in (base, db_only, full))
    for smaller, larger in ((base, db_only), (db_only, full), (base, full)):
        assert smaller.signature <= larger.signature
        for resource in smaller.resources:
            twin = larger.named(resource.typ, resource.name)
            assert twin.inputs == resource.inputs, f"{resource.typ} {resource.name} differs"


def test_database_only_does_not_depend_on_the_service_security_group() -> None:
    d = deploy(inputs("database_only"))
    assert not any("service-security-group" in s for r in d.resources for s in strings(r.inputs))


# --- outputs -----------------------------------------------------------------------------

BASE_OUTPUTS = {"ecr_repository_url", "log_group"}
DATABASE_OUTPUTS = {"database_endpoint", "database_identifier"}
SERVICE_OUTPUTS = {"url", "service_arn", "service_name", "cluster"}


def test_output_names_are_the_documented_ones() -> None:
    documented = {
        "ecr_repository_url",
        "log_group",
        "url",
        "service_arn",
        "service_name",
        "cluster",
        "database_endpoint",
        "database_identifier",
    }
    assert set(OUTPUT_NAMES) == documented
    assert len(OUTPUT_NAMES) == len(documented)


@pytest.mark.parametrize(
    ("mode", "present"),
    [
        ("base", BASE_OUTPUTS),
        ("database_only", BASE_OUTPUTS | DATABASE_OUTPUTS),
        ("full", BASE_OUTPUTS | DATABASE_OUTPUTS | SERVICE_OUTPUTS),
    ],
)
def test_outputs_are_present_in_the_right_modes_and_none_otherwise(
    mode: Any, present: set[str]
) -> None:
    out = deploy(inputs(mode)).outputs
    assert set(out) == set(OUTPUT_NAMES)
    for name in OUTPUT_NAMES:
        if name in present:
            assert out[name] is not None, name
        else:
            assert out[name] is None, name


def test_full_without_a_database_has_no_database_outputs() -> None:
    out = deploy(inputs("full", make_project(database=False))).outputs
    assert out["database_endpoint"] is None
    assert out["database_identifier"] is None
    assert out["url"] is not None


def test_output_values() -> None:
    out = deploy(inputs("full")).outputs
    assert out["ecr_repository_url"].endswith(".amazonaws.com/ownyard-myapp-web")
    assert ":" not in out["ecr_repository_url"].rsplit("/", 1)[1]  # no tag
    assert out["log_group"] == "ownyard-myapp-web"
    assert out["url"] == "https://web-ab12.ecs.us-east-1.on.aws"
    assert out["service_name"] == "ownyard-myapp-web"
    assert out["cluster"] == "ownyard-myapp"
    assert out["database_endpoint"].endswith(":5432")
    assert out["database_identifier"] == "ownyard-myapp-main"


def test_there_is_no_secret_arns_output() -> None:
    assert "secret_arns" not in OUTPUT_NAMES


def test_program_exports_every_output_name(monkeypatch: pytest.MonkeyPatch) -> None:
    exported: dict[str, Any] = {}
    monkeypatch.setattr(pulumi, "export", lambda name, value: exported.__setitem__(name, value))
    for mode in ("base", "database_only", "full"):
        exported.clear()
        run(lambda m=mode: program(inputs(m))())  # type: ignore[misc]
        assert list(exported) == list(OUTPUT_NAMES), mode


# --- input checks ------------------------------------------------------------------------


def test_full_without_an_image_raises_before_any_resource() -> None:
    bad = StackInputs(project=make_project(), mode="full", image_uri=None)

    def attempt() -> None:
        with pytest.raises(ValueError, match="image_uri"):
            program(bad)
        with pytest.raises(ValueError, match="image_uri"):
            declare(bad)

    deployed, _ = run(attempt)
    assert deployed.resources == []


def test_full_with_an_empty_image_raises() -> None:
    with pytest.raises(ValueError, match="image_uri"):
        program(StackInputs(project=make_project(), mode="full", image_uri=""))


def test_unknown_mode_raises() -> None:
    with pytest.raises(ValueError, match="mode"):
        program(StackInputs(project=make_project(), mode="everything"))  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", ["base", "database_only"])
def test_other_modes_need_no_image(mode: Any) -> None:
    program(StackInputs(project=make_project(), mode=mode))


# --- user secret ARNs --------------------------------------------------------------------

WANTED = ["STRIPE_KEY", "SENTRY_DSN"]


def test_the_stack_creates_no_user_secret_in_any_mode() -> None:
    for mode in ("base", "database_only", "full"):
        d = deploy(inputs(mode))
        assert [s.inputs["name"] for s in d.of_type(SECRET_TYPE)] == (
            [] if mode == "base" else ["ownyard/myapp/database-main"]
        )


def test_full_without_a_secret_arn_raises_and_names_it() -> None:
    bad = inputs("full", secret_arns={"STRIPE_KEY": "arn:x"})
    with pytest.raises(ValueError, match="SENTRY_DSN") as err:
        program(bad)
    assert "STRIPE_KEY" not in str(err.value)
    with pytest.raises(ValueError, match="SENTRY_DSN"):
        declare(bad)


def test_full_with_no_secret_arns_names_every_missing_one() -> None:
    with pytest.raises(ValueError, match="STRIPE_KEY, SENTRY_DSN"):
        program(inputs("full", secret_arns={}))


def test_full_with_an_unexpected_secret_name_raises_and_names_it() -> None:
    arns = {**user_arns("myapp", WANTED), "SURPRISE": "arn:x"}
    with pytest.raises(ValueError, match="SURPRISE"):
        program(inputs("full", secret_arns=arns))


def test_a_missing_arn_raises_before_any_resource() -> None:
    bad = inputs("full", secret_arns={})

    def attempt() -> None:
        with pytest.raises(ValueError, match="secret_arns"):
            declare(bad)

    deployed, _ = run(attempt)
    assert deployed.resources == []


@pytest.mark.parametrize("mode", ["base", "database_only"])
def test_other_modes_ignore_secret_arns(mode: Any) -> None:
    stray = {"NOT_IN_PROJECT": "arn:x"}
    assert names(deploy(inputs(mode, secret_arns=stray))) == names(deploy(inputs(mode)))
    program(inputs(mode, secret_arns=stray))


def test_full_with_no_secrets_needs_no_arns() -> None:
    program(inputs("full", make_project(secrets=[]), secret_arns={}))
