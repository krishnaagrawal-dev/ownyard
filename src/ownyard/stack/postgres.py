"""Random password, RDS instance and the Secrets Manager secret holding the connection URL."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

import pulumi
import pulumi_aws as aws
import pulumi_random as random

from ownyard.project import Database
from ownyard.stack.naming import Names
from ownyard.stack.network import DATABASE_PORT

MASTER_USERNAME = "app"
DATABASE_NAME = "app"
BACKUP_RETENTION_DAYS = 7


@dataclass(frozen=True)
class DatabaseResources:
    password: random.RandomPassword
    instance: aws.rds.Instance
    url_secret: aws.secretsmanager.Secret
    url_secret_version: aws.secretsmanager.SecretVersion


def connection_url(user: str, password: str, host: str, port: int, database: str) -> str:
    # The password is alphanumeric (special=False below) and is URL-encoded as well.
    # sslmode=require: RDS for PostgreSQL 15 and later rejects connections without TLS.
    return (
        f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{database}"
        "?sslmode=require"
    )


def create_database(
    names: Names,
    database: Database,
    security_group: aws.ec2.SecurityGroup,
    *,
    deletion_protection: bool,
    final_snapshot_id: str | None,
    opts: pulumi.ResourceOptions,
) -> DatabaseResources:
    # Alphanumeric only: RDS rejects "/", "@", quotes and spaces, and this keeps URLs simple.
    password = random.RandomPassword("database-password", length=32, special=False)

    # No db_subnet_group_name: the instance lands in the default VPC's "default" subnet group,
    # which is the VPC the security group was looked up in.
    instance = aws.rds.Instance(
        "database",
        identifier=names.database_identifier,
        engine="postgres",
        engine_version=database.version,
        instance_class=database.instance,
        allocated_storage=database.storage_gb,
        storage_type="gp3",
        storage_encrypted=True,
        publicly_accessible=False,
        multi_az=False,
        db_name=DATABASE_NAME,
        username=MASTER_USERNAME,
        password=password.result,
        port=DATABASE_PORT,
        vpc_security_group_ids=[security_group.id],
        backup_retention_period=BACKUP_RETENTION_DAYS,
        copy_tags_to_snapshot=True,
        deletion_protection=deletion_protection,
        skip_final_snapshot=final_snapshot_id is None,
        final_snapshot_identifier=final_snapshot_id,
        # `down` turns deletion protection off and deletes in the same run; a change that waits
        # for the maintenance window would make the delete fail.
        apply_immediately=True,
        opts=opts,
    )

    # password.result is a secret output, so the URL derived from it is a secret too.
    url: pulumi.Output[str] = pulumi.Output.all(
        password.result, instance.address, instance.port
    ).apply(lambda v: connection_url(MASTER_USERNAME, v[0], v[1], v[2], DATABASE_NAME))
    url_secret = aws.secretsmanager.Secret(
        "database-url-secret",
        name=names.database_url_secret,
        description="ownyard database connection URL",
        recovery_window_in_days=0,
        opts=opts,
    )
    url_version = aws.secretsmanager.SecretVersion(
        "database-url-secret-version",
        secret_id=url_secret.id,
        secret_string=url,
        opts=opts,
    )
    return DatabaseResources(password, instance, url_secret, url_version)
