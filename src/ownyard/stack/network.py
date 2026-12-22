"""The default VPC and its default subnets (looked up, never created) and the security groups."""

from __future__ import annotations

from dataclasses import dataclass

import pulumi
import pulumi_aws as aws

from ownyard.stack.naming import Names

DATABASE_PORT = 5432
# Express Mode needs public subnets in at least two availability zones. The service gets exactly
# this many: each load balancer zone costs a public IPv4 address, and the cost estimate assumes two.
MIN_SUBNETS = 2
SERVICE_SUBNET_COUNT = 2


class NoDefaultVpcError(Exception):
    """The region has no usable default VPC. The message starts with `no_default_vpc:`."""


@dataclass(frozen=True)
class DefaultNetwork:
    vpc_id: pulumi.Output[str]
    subnet_ids: pulumi.Output[list[str]]


def check_subnets(ids: list[str]) -> list[str]:
    """The service subnets: the first SERVICE_SUBNET_COUNT of the default subnets by id."""
    if len(ids) < MIN_SUBNETS:
        raise NoDefaultVpcError(
            f"no_default_vpc: found {len(ids)} default subnet(s) in the default VPC, "
            f"need at least {MIN_SUBNETS} in different availability zones. "
            "Create a default VPC with `aws ec2 create-default-vpc` or "
            "`aws ec2 create-default-subnet --availability-zone <az>`."
        )
    return sorted(ids)[:SERVICE_SUBNET_COUNT]


def lookup_default_network(provider: aws.Provider) -> DefaultNetwork:
    # With no default VPC the provider fails this lookup with "no matching EC2 VPC found".
    invoke = pulumi.InvokeOutputOptions(provider=provider)
    vpc = aws.ec2.get_vpc_output(default=True, opts=invoke)
    subnets = aws.ec2.get_subnets_output(
        filters=vpc.id.apply(
            lambda vpc_id: [
                aws.ec2.GetSubnetsFilterArgs(name="vpc-id", values=[vpc_id]),
                aws.ec2.GetSubnetsFilterArgs(name="default-for-az", values=["true"]),
            ]
        ),
        opts=invoke,
    )
    return DefaultNetwork(vpc_id=vpc.id, subnet_ids=subnets.ids.apply(check_subnets))


def service_security_group(
    names: Names, network: DefaultNetwork, opts: pulumi.ResourceOptions
) -> aws.ec2.SecurityGroup:
    # No ingress is declared here. The load balancer path is expected to come from Express Mode's
    # own security groups (to be confirmed on a real account). Egress is open so the task can
    # pull from ECR, read secrets and reach the database.
    return aws.ec2.SecurityGroup(
        "service-security-group",
        name=names.service_security_group,
        description="ownyard service tasks",
        vpc_id=network.vpc_id,
        egress=[
            aws.ec2.SecurityGroupEgressArgs(
                protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"]
            )
        ],
        opts=opts,
    )


def database_security_group(
    names: Names, network: DefaultNetwork, opts: pulumi.ResourceOptions
) -> aws.ec2.SecurityGroup:
    # No inline rules at all: the only ingress is the separate rule in `database_ingress_rule`.
    return aws.ec2.SecurityGroup(
        "database-security-group",
        name=names.database_security_group,
        description="ownyard database",
        vpc_id=network.vpc_id,
        opts=opts,
    )


def database_ingress_rule(
    database_sg: aws.ec2.SecurityGroup,
    service_sg: aws.ec2.SecurityGroup,
    opts: pulumi.ResourceOptions,
) -> aws.vpc.SecurityGroupIngressRule:
    return aws.vpc.SecurityGroupIngressRule(
        "database-ingress-from-service",
        security_group_id=database_sg.id,
        referenced_security_group_id=service_sg.id,
        ip_protocol="tcp",
        from_port=DATABASE_PORT,
        to_port=DATABASE_PORT,
        description="postgres from the ownyard service",
        opts=opts,
    )
