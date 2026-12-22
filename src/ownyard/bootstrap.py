"""State storage for the Pulumi stack: one S3 bucket and one KMS key per account and region.

Both are created on first use and never deleted by ownyard. `find_state` only reads;
`ensure_state` creates what is missing and re-applies the bucket settings on every run.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from botocore.exceptions import ClientError

from ownyard.engine_api import EngineError

if TYPE_CHECKING:
    from mypy_boto3_ecr import ECRClient
    from mypy_boto3_ecs import ECSClient
    from mypy_boto3_kms import KMSClient
    from mypy_boto3_logs import CloudWatchLogsClient
    from mypy_boto3_rds import RDSClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_secretsmanager import SecretsManagerClient
    from mypy_boto3_sts import STSClient

KMS_ALIAS = "alias/ownyard-state"
_BUCKET_MISSING = {"404", "NoSuchBucket", "NotFound"}


@dataclass(frozen=True)
class Identity:
    account_id: str
    arn: str


class AwsClients:
    """Every boto3 client the engine uses, created lazily for one region.

    `make` maps a service name to a client; tests pass one that returns stubbed clients.
    """

    def __init__(self, region: str, make: Callable[[str], Any] | None = None) -> None:
        self.region = region
        self._make = make or self._boto3_client
        self._cache: dict[str, Any] = {}
        self._identity: Identity | None = None

    def _boto3_client(self, service: str) -> Any:
        import boto3
        from botocore.config import Config

        config = Config(retries={"max_attempts": 5, "mode": "standard"})
        return boto3.client(service, region_name=self.region, config=config)  # type: ignore[call-overload]  # service name is dynamic

    def _get(self, service: str) -> Any:
        if service not in self._cache:
            self._cache[service] = self._make(service)
        return self._cache[service]

    def identity(self) -> Identity:
        """Who the credentials belong to. One `sts:GetCallerIdentity` call per instance."""
        if self._identity is None:
            who = self.sts.get_caller_identity()
            self._identity = Identity(who["Account"], who["Arn"])
        return self._identity

    @property
    def sts(self) -> STSClient:
        return cast("STSClient", self._get("sts"))

    @property
    def s3(self) -> S3Client:
        return cast("S3Client", self._get("s3"))

    @property
    def kms(self) -> KMSClient:
        return cast("KMSClient", self._get("kms"))

    @property
    def ecr(self) -> ECRClient:
        return cast("ECRClient", self._get("ecr"))

    @property
    def ecs(self) -> ECSClient:
        return cast("ECSClient", self._get("ecs"))

    @property
    def rds(self) -> RDSClient:
        return cast("RDSClient", self._get("rds"))

    @property
    def logs(self) -> CloudWatchLogsClient:
        return cast("CloudWatchLogsClient", self._get("logs"))

    @property
    def secretsmanager(self) -> SecretsManagerClient:
        return cast("SecretsManagerClient", self._get("secretsmanager"))


ClientFactory = Callable[[str], AwsClients]


def default_clients(region: str) -> AwsClients:
    return AwsClients(region)


@dataclass(frozen=True)
class StateInfo:
    account_id: str
    region: str
    bucket: str
    key_arn: str

    @property
    def backend_url(self) -> str:
        return f"s3://{self.bucket}"

    @property
    def secrets_provider(self) -> str:
        return f"awskms://{KMS_ALIAS}?region={self.region}"


def bucket_name(account_id: str, region: str) -> str:
    return f"ownyard-state-{account_id}-{region}"


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _account_id(clients: AwsClients) -> str:
    return clients.identity().account_id


def _bucket_exists(clients: AwsClients, bucket: str) -> bool:
    try:
        clients.s3.head_bucket(Bucket=bucket)
    except ClientError as exc:
        code = _code(exc)
        if code in _BUCKET_MISSING:
            return False
        if code in {"403", "AccessDenied", "Forbidden"}:
            raise EngineError(
                "aws_error",
                f"The state bucket {bucket} cannot be read with these credentials.",
                ["The bucket may belong to another account, or this identity lacks s3:ListBucket."],
            ) from exc
        raise
    return True


def _find_key_arn(clients: AwsClients) -> str | None:
    try:
        meta = clients.kms.describe_key(KeyId=KMS_ALIAS)["KeyMetadata"]
    except ClientError as exc:
        if _code(exc) == "NotFoundException":
            return None
        raise
    state = meta.get("KeyState", "Enabled")
    if state != "Enabled":
        raise EngineError(
            "aws_error",
            f"The KMS key behind {KMS_ALIAS} is {state}, so Pulumi secrets cannot be encrypted.",
            ["Re-enable the key or cancel its deletion in the AWS console, then retry."],
        )
    return meta["Arn"]


def find_state(clients: AwsClients) -> StateInfo | None:
    """The state bucket and key if both exist. Creates nothing."""
    account = _account_id(clients)
    bucket = bucket_name(account, clients.region)
    if not _bucket_exists(clients, bucket):
        return None
    key_arn = _find_key_arn(clients)
    if key_arn is None:
        return None
    return StateInfo(account, clients.region, bucket, key_arn)


def _create_bucket(clients: AwsClients, bucket: str) -> None:
    kwargs: dict[str, Any] = {"Bucket": bucket}
    if clients.region != "us-east-1":
        kwargs["CreateBucketConfiguration"] = {"LocationConstraint": clients.region}
    try:
        clients.s3.create_bucket(**kwargs)
    except ClientError as exc:
        if _code(exc) == "BucketAlreadyOwnedByYou":
            return
        raise
    clients.s3.get_waiter("bucket_exists").wait(Bucket=bucket)


def _secure_bucket(clients: AwsClients, bucket: str) -> None:
    s3 = clients.s3
    s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )


def _create_key(clients: AwsClients) -> str:
    kms = clients.kms
    created = kms.create_key(
        Description="ownyard state encryption (Pulumi secrets)",
        Tags=[{"TagKey": "ownyard:managed", "TagValue": "true"}],
    )["KeyMetadata"]
    try:
        kms.create_alias(AliasName=KMS_ALIAS, TargetKeyId=created["KeyId"])
    except ClientError as exc:
        if _code(exc) != "AlreadyExistsException":
            raise
        # A parallel run won the race for the alias: drop our unused key and use theirs.
        kms.schedule_key_deletion(KeyId=created["KeyId"], PendingWindowInDays=7)
        found = _find_key_arn(clients)
        if found is None:
            raise
        return found
    kms.enable_key_rotation(KeyId=created["KeyId"])
    return created["Arn"]


def ensure_state(clients: AwsClients) -> StateInfo:
    """Create the bucket and key if missing and re-apply the bucket settings. Safe to repeat."""
    account = _account_id(clients)
    bucket = bucket_name(account, clients.region)
    if not _bucket_exists(clients, bucket):
        _create_bucket(clients, bucket)
    _secure_bucket(clients, bucket)
    key_arn = _find_key_arn(clients) or _create_key(clients)
    return StateInfo(account, clients.region, bucket, key_arn)
