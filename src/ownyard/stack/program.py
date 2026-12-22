"""The Pulumi program: which resources exist in which mode, and what the stack exports."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import pulumi
import pulumi_aws as aws

from ownyard.project import Project
from ownyard.stack import budget, iam, network, postgres, web
from ownyard.stack.naming import Names, tags

Mode = Literal["base", "database_only", "full"]
MODES: tuple[Mode, ...] = ("base", "database_only", "full")

OUT_ECR_REPOSITORY_URL = "ecr_repository_url"
OUT_LOG_GROUP = "log_group"
OUT_URL = "url"
OUT_SERVICE_ARN = "service_arn"
OUT_SERVICE_NAME = "service_name"
OUT_CLUSTER = "cluster"
OUT_DATABASE_ENDPOINT = "database_endpoint"
OUT_DATABASE_IDENTIFIER = "database_identifier"

OUTPUT_NAMES: tuple[str, ...] = (
    OUT_ECR_REPOSITORY_URL,
    OUT_LOG_GROUP,
    OUT_URL,
    OUT_SERVICE_ARN,
    OUT_SERVICE_NAME,
    OUT_CLUSTER,
    OUT_DATABASE_ENDPOINT,
    OUT_DATABASE_IDENTIFIER,
)


@dataclass(frozen=True)
class StackInputs:
    project: Project
    mode: Mode
    image_uri: str | None = None  # required when mode == "full"
    # User secret name -> ARN, looked up by the engine. Every name in the service's `secrets` is
    # required in "full" mode; other modes ignore the field.
    secret_arns: Mapping[str, str] = field(default_factory=dict)
    database_deletion_protection: bool = True
    database_final_snapshot_id: str | None = None  # None means skip the final snapshot


def _validate(inputs: StackInputs) -> None:
    if inputs.mode not in MODES:
        raise ValueError(f"unknown stack mode {inputs.mode!r}; use one of {', '.join(MODES)}")
    if inputs.mode == "full" and not inputs.image_uri:
        raise ValueError("mode 'full' needs image_uri: the image must be built and pushed first")
    Names.of(inputs.project)  # checks the one-service, at-most-one-database shape
    if inputs.mode == "full":
        wanted = next(iter(inputs.project.service.values())).secrets
        missing = [name for name in wanted if name not in inputs.secret_arns]
        extra = sorted(set(inputs.secret_arns) - set(wanted))
        if missing:
            raise ValueError(f"secret_arns has no ARN for: {', '.join(missing)}")
        if extra:
            raise ValueError(f"secret_arns has names the project does not use: {', '.join(extra)}")


def _provider(project: Project) -> aws.Provider:
    # Region and tags come from here, so nothing depends on ambient Pulumi or AWS configuration.
    return aws.Provider(
        "aws",
        region=project.region,
        default_tags=aws.ProviderDefaultTagsArgs(tags=tags(project.name)),
    )


def declare(inputs: StackInputs) -> dict[str, pulumi.Output[Any] | None]:
    """Declare the resources for `inputs.mode` and return every stack output by name."""
    _validate(inputs)
    project = inputs.project
    names = Names.of(project)
    service = next(iter(project.service.values()))
    database = next(iter(project.database.values()), None)
    with_database = inputs.mode in ("database_only", "full") and database is not None
    full = inputs.mode == "full"

    provider = _provider(project)
    opts = pulumi.ResourceOptions(provider=provider)
    outputs: dict[str, pulumi.Output[Any] | None] = dict.fromkeys(OUTPUT_NAMES)

    # base
    repository, _lifecycle = web.create_repository(names, opts)
    log_group = web.create_log_group(names, opts)
    # In base, so a `down` that keeps the database (database_only) keeps the alert too.
    if project.budget is not None:
        budget.create_budget(names, project.budget, opts)
    outputs[OUT_ECR_REPOSITORY_URL] = repository.repository_url
    outputs[OUT_LOG_GROUP] = log_group.name

    # database_only
    db_instance: postgres.DatabaseResources | None = None
    db_sg: aws.ec2.SecurityGroup | None = None
    net = network.lookup_default_network(provider) if (with_database or full) else None
    if with_database and database is not None and net is not None:
        db_sg = network.database_security_group(names, net, opts)
        db_instance = postgres.create_database(
            names,
            database,
            db_sg,
            deletion_protection=inputs.database_deletion_protection,
            final_snapshot_id=inputs.database_final_snapshot_id,
            opts=opts,
        )
        outputs[OUT_DATABASE_ENDPOINT] = db_instance.instance.endpoint
        outputs[OUT_DATABASE_IDENTIFIER] = db_instance.instance.identifier

    # full
    if full and net is not None and inputs.image_uri is not None:
        service_sg = network.service_security_group(names, net, opts)
        depends_on: list[pulumi.Resource] = []
        container_secrets: dict[str, pulumi.Input[str]] = {
            name: inputs.secret_arns[name] for name in service.secrets
        }
        all_secret_arns: list[pulumi.Input[str]] = list(container_secrets.values())
        if db_instance is not None and db_sg is not None and database is not None:
            depends_on.append(network.database_ingress_rule(db_sg, service_sg, opts))
            container_secrets[database.env_var] = db_instance.url_secret.arn
            all_secret_arns.append(db_instance.url_secret.arn)
        cluster = web.create_cluster(names, opts)
        roles = iam.create_roles(
            names, project.region, iam.lookup_account(provider), all_secret_arns, opts
        )
        depends_on.extend(roles.attachments)
        express = web.create_service(
            names,
            service,
            image_uri=inputs.image_uri,
            log_group=log_group,
            cluster=cluster,
            execution_role=roles.execution,
            infrastructure_role=roles.infrastructure,
            task_role=roles.task,
            security_group=service_sg,
            subnet_ids=net.subnet_ids,
            secret_arns=container_secrets,
            depends_on=depends_on,
            opts=opts,
        )
        outputs[OUT_URL] = express.ingress_paths.apply(web.public_url)
        outputs[OUT_SERVICE_ARN] = express.service_arn
        outputs[OUT_SERVICE_NAME] = express.service_name
        outputs[OUT_CLUSTER] = express.cluster
    return outputs


def program(inputs: StackInputs) -> Callable[[], None]:
    """A Pulumi inline program for `inputs`. Raises ValueError now, before anything is declared."""
    _validate(inputs)

    def run() -> None:
        for name, value in declare(inputs).items():
            pulumi.export(name, value)

    return run
