"""Physical names and tags for every resource in the stack.

Every name is `ownyard-<project>` or starts with `ownyard-<project>-`, except the database
connection secret, which is `ownyard/<project>/database-<database key>`. User secrets are not
named here: the user creates them and the engine passes their ARNs in.

Length limits applied (AWS maximum, in characters):
  IAM role 64, RDS identifier 63, security group 255, ECR repository 256, log group 512,
  Secrets Manager secret 512, ECS service 255, ECS cluster 255, budget 100.
With the project model's limits (name 24, key 15) no name reaches these limits today; `truncate`
keeps that true if a limit changes. An over-long name is cut and ends in "-" plus the first
8 hex characters of the SHA-256 of the full name, so the result is deterministic and distinct.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from ownyard.project import Project

IAM_ROLE_LIMIT = 64
RDS_IDENTIFIER_LIMIT = 63
SECURITY_GROUP_LIMIT = 255
ECR_REPOSITORY_LIMIT = 256
LOG_GROUP_LIMIT = 512
SECRET_LIMIT = 512
ECS_SERVICE_LIMIT = 255
ECS_CLUSTER_LIMIT = 255
BUDGET_LIMIT = 100

TAG_PROJECT = "ownyard:project"
TAG_MANAGED = "ownyard:managed"


def tags(project_name: str) -> dict[str, str]:
    return {TAG_PROJECT: project_name, TAG_MANAGED: "true"}


def truncate(name: str, limit: int) -> str:
    """Return `name` unchanged if it fits, else a deterministic shortened form of `limit` chars."""
    if len(name) <= limit:
        return name
    digest = hashlib.sha256(name.encode()).hexdigest()[:8]
    return f"{name[: limit - 9].rstrip('-')}-{digest}"


def rds_identifier(name: str) -> str:
    """RDS identifiers may not contain "--" (a project name may). Collapse it, keep it distinct."""
    collapsed = re.sub(r"-{2,}", "-", name)
    if collapsed != name:
        digest = hashlib.sha256(name.encode()).hexdigest()[:8]
        collapsed = f"{collapsed}-{digest}"
    return truncate(collapsed, RDS_IDENTIFIER_LIMIT)


@dataclass(frozen=True)
class Names:
    project: str
    service_key: str
    database_key: str | None

    @classmethod
    def of(cls, project: Project) -> Names:
        if len(project.service) != 1:
            raise ValueError(f"exactly one service is supported, found {len(project.service)}")
        if len(project.database) > 1:
            raise ValueError(f"at most one database is supported, found {len(project.database)}")
        return cls(
            project=project.name,
            service_key=next(iter(project.service)),
            database_key=next(iter(project.database), None),
        )

    @property
    def prefix(self) -> str:
        return f"ownyard-{self.project}-"

    @property
    def ecr_repository(self) -> str:
        return truncate(f"{self.prefix}{self.service_key}", ECR_REPOSITORY_LIMIT)

    @property
    def log_group(self) -> str:
        return truncate(f"{self.prefix}{self.service_key}", LOG_GROUP_LIMIT)

    @property
    def cluster(self) -> str:
        return truncate(f"ownyard-{self.project}", ECS_CLUSTER_LIMIT)

    @property
    def service(self) -> str:
        return truncate(f"{self.prefix}{self.service_key}", ECS_SERVICE_LIMIT)

    @property
    def service_security_group(self) -> str:
        return truncate(f"{self.prefix}{self.service_key}-svc", SECURITY_GROUP_LIMIT)

    @property
    def database_security_group(self) -> str:
        return truncate(f"{self.prefix}db", SECURITY_GROUP_LIMIT)

    @property
    def execution_role(self) -> str:
        return truncate(f"{self.prefix}exec", IAM_ROLE_LIMIT)

    @property
    def infrastructure_role(self) -> str:
        return truncate(f"{self.prefix}infra", IAM_ROLE_LIMIT)

    @property
    def task_role(self) -> str:
        return truncate(f"{self.prefix}task", IAM_ROLE_LIMIT)

    @property
    def budget(self) -> str:
        return truncate(f"{self.prefix}monthly", BUDGET_LIMIT)

    @property
    def database_identifier(self) -> str:
        if self.database_key is None:
            raise ValueError("the project has no database")
        return rds_identifier(f"{self.prefix}{self.database_key}")

    @property
    def database_url_secret(self) -> str:
        if self.database_key is None:
            raise ValueError("the project has no database")
        return truncate(f"ownyard/{self.project}/database-{self.database_key}", SECRET_LIMIT)
