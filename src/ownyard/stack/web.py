"""ECR repository, log group and the Express Mode service."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

import pulumi
import pulumi_aws as aws

from ownyard.project import Service
from ownyard.stack.naming import Names

KEEP_IMAGES = 10
LOG_RETENTION_DAYS = 30
# The provider requires a metric and a target value for every scaling target.
SCALING_METRIC = "AVERAGE_CPU"
SCALING_TARGET_PERCENT = 60


def create_repository(
    names: Names, opts: pulumi.ResourceOptions
) -> tuple[aws.ecr.Repository, aws.ecr.LifecyclePolicy]:
    repository = aws.ecr.Repository(
        "ecr-repository",
        name=names.ecr_repository,
        image_tag_mutability="MUTABLE",
        image_scanning_configuration=aws.ecr.RepositoryImageScanningConfigurationArgs(
            scan_on_push=True
        ),
        force_delete=True,
        opts=opts,
    )
    lifecycle = aws.ecr.LifecyclePolicy(
        "ecr-lifecycle",
        repository=repository.name,
        policy=json.dumps(
            {
                "rules": [
                    {
                        "rulePriority": 1,
                        "description": f"keep the last {KEEP_IMAGES} images",
                        "selection": {
                            "tagStatus": "any",
                            "countType": "imageCountMoreThan",
                            "countNumber": KEEP_IMAGES,
                        },
                        "action": {"type": "expire"},
                    }
                ]
            }
        ),
        opts=opts,
    )
    return repository, lifecycle


def create_log_group(names: Names, opts: pulumi.ResourceOptions) -> aws.cloudwatch.LogGroup:
    return aws.cloudwatch.LogGroup(
        "log-group",
        name=names.log_group,
        retention_in_days=LOG_RETENTION_DAYS,
        opts=opts,
    )


def create_cluster(names: Names, opts: pulumi.ResourceOptions) -> aws.ecs.Cluster:
    # A dedicated cluster: the shared "default" one may not exist in a fresh account.
    return aws.ecs.Cluster("ecs-cluster", name=names.cluster, opts=opts)


def create_service(
    names: Names,
    service: Service,
    *,
    image_uri: str,
    log_group: aws.cloudwatch.LogGroup,
    cluster: aws.ecs.Cluster,
    execution_role: aws.iam.Role,
    infrastructure_role: aws.iam.Role,
    task_role: aws.iam.Role,
    security_group: aws.ec2.SecurityGroup,
    subnet_ids: pulumi.Output[list[str]],
    secret_arns: Mapping[str, pulumi.Input[str]],
    depends_on: Sequence[pulumi.Resource],
    opts: pulumi.ResourceOptions,
) -> aws.ecs.ExpressGatewayService:
    """`secret_arns` maps every container secret name (user secrets and the database variable)."""
    container = aws.ecs.ExpressGatewayServicePrimaryContainerArgs(
        image=image_uri,
        container_port=service.port,
        environments=[
            aws.ecs.ExpressGatewayServicePrimaryContainerEnvironmentArgs(name=k, value=v)
            for k, v in service.env.items()
        ],
        secrets=[
            aws.ecs.ExpressGatewayServicePrimaryContainerSecretArgs(name=k, value_from=arn)
            for k, arn in secret_arns.items()
        ],
        aws_logs_configurations=[
            aws.ecs.ExpressGatewayServicePrimaryContainerAwsLogsConfigurationArgs(
                log_group=log_group.name, log_stream_prefix=names.service_key
            )
        ],
    )
    return aws.ecs.ExpressGatewayService(
        "express-service",
        service_name=names.service,
        cluster=cluster.name,
        primary_container=container,
        execution_role_arn=execution_role.arn,
        infrastructure_role_arn=infrastructure_role.arn,
        task_role_arn=task_role.arn,
        health_check_path=service.health_check_path,
        cpu=str(service.cpu),
        memory=str(service.memory),
        network_configurations=[
            aws.ecs.ExpressGatewayServiceNetworkConfigurationArgs(
                security_groups=[security_group.id], subnets=subnet_ids
            )
        ],
        scaling_targets=[
            aws.ecs.ExpressGatewayServiceScalingTargetArgs(
                min_task_count=service.min_instances,
                max_task_count=service.max_instances,
                auto_scaling_metric=SCALING_METRIC,
                auto_scaling_target_value=SCALING_TARGET_PERCENT,
            )
        ],
        wait_for_steady_state=True,
        opts=pulumi.ResourceOptions.merge(
            opts, pulumi.ResourceOptions(depends_on=[cluster, *depends_on])
        ),
    )


def public_url(paths: Sequence[aws.ecs.outputs.ExpressGatewayServiceIngressPath]) -> str | None:
    """The HTTPS URL of the public ingress path, or the first path if none says PUBLIC."""
    if not paths:
        return None
    chosen = next((p for p in paths if p.access_type.upper() == "PUBLIC"), paths[0])
    endpoint = chosen.endpoint
    return endpoint if endpoint.startswith("https://") else f"https://{endpoint}"
