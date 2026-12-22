import pytest

from engine_fakes import (
    ACCOUNT,
    BUCKET,
    IDENTITY,
    KEY_ARN,
    REGION,
    StubbedAws,
    queue_bucket_settings,
    queue_caller_identity,
    queue_ensure_existing,
    queue_state_missing,
    queue_state_present,
)
from ownyard import bootstrap
from ownyard.engine_api import EngineError

# The bucket_exists waiter reads the HTTP status of the response.
WAITER_OK: dict[str, object] = {"ResponseMetadata": {"HTTPStatusCode": 200}}
KEY_META = {"KeyMetadata": {"KeyId": "k", "Arn": KEY_ARN, "KeyState": "Enabled"}}


def test_bucket_name_has_account_and_region() -> None:
    assert (
        bootstrap.bucket_name("111122223333", "eu-west-1") == "ownyard-state-111122223333-eu-west-1"
    )


def test_state_info_urls() -> None:
    state = bootstrap.StateInfo(ACCOUNT, REGION, BUCKET, KEY_ARN)
    assert state.backend_url == f"s3://{BUCKET}"
    assert state.secrets_provider == "awskms://alias/ownyard-state?region=us-east-1"


# find_state only reads


def test_find_state_when_both_exist() -> None:
    aws = StubbedAws()
    queue_state_present(aws)
    found = bootstrap.find_state(aws.clients)
    assert found == bootstrap.StateInfo(ACCOUNT, REGION, BUCKET, KEY_ARN)
    aws.assert_all_used()


def test_find_state_without_bucket_does_not_touch_kms_or_create_anything() -> None:
    aws = StubbedAws()
    queue_state_missing(aws)
    assert bootstrap.find_state(aws.clients) is None
    aws.assert_all_used()  # only sts + head_bucket were queued; any other call would raise


def test_find_state_without_key_is_none() -> None:
    aws = StubbedAws()
    queue_caller_identity(aws)
    aws.stub("s3").add_response("head_bucket", {})
    aws.stub("kms").add_client_error("describe_key", "NotFoundException")
    assert bootstrap.find_state(aws.clients) is None
    aws.assert_all_used()


def test_find_state_forbidden_bucket_is_an_aws_error() -> None:
    aws = StubbedAws()
    queue_caller_identity(aws)
    aws.stub("s3").add_client_error("head_bucket", "403", http_status_code=403)
    with pytest.raises(EngineError) as raised:
        bootstrap.find_state(aws.clients)
    assert raised.value.code == "aws_error"
    assert BUCKET in raised.value.message


def test_find_state_key_pending_deletion_is_an_aws_error() -> None:
    aws = StubbedAws()
    queue_caller_identity(aws)
    aws.stub("s3").add_response("head_bucket", {})
    aws.stub("kms").add_response(
        "describe_key",
        {"KeyMetadata": {"KeyId": "k", "Arn": KEY_ARN, "KeyState": "PendingDeletion"}},
    )
    with pytest.raises(EngineError) as raised:
        bootstrap.find_state(aws.clients)
    assert raised.value.code == "aws_error"
    assert "PendingDeletion" in raised.value.message


# ensure_state creates what is missing


def queue_fresh_state(aws: StubbedAws, *, location: str | None) -> None:
    queue_caller_identity(aws)
    s3, kms = aws.stub("s3"), aws.stub("kms")
    s3.add_client_error("head_bucket", "404", http_status_code=404)
    create: dict[str, object] = {"Bucket": BUCKET}
    if location:
        create["CreateBucketConfiguration"] = {"LocationConstraint": location}
    s3.add_response("create_bucket", {}, create)
    s3.add_response("head_bucket", WAITER_OK, {"Bucket": BUCKET})  # the bucket_exists waiter
    s3.add_response(
        "put_bucket_versioning",
        {},
        {"Bucket": BUCKET, "VersioningConfiguration": {"Status": "Enabled"}},
    )
    s3.add_response(
        "put_bucket_encryption",
        {},
        {
            "Bucket": BUCKET,
            "ServerSideEncryptionConfiguration": {
                "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
            },
        },
    )
    s3.add_response(
        "put_public_access_block",
        {},
        {
            "Bucket": BUCKET,
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "IgnorePublicAcls": True,
                "BlockPublicPolicy": True,
                "RestrictPublicBuckets": True,
            },
        },
    )
    kms.add_client_error("describe_key", "NotFoundException")
    kms.add_response("create_key", {"KeyMetadata": {"KeyId": "k", "Arn": KEY_ARN}})
    kms.add_response("create_alias", {}, {"AliasName": "alias/ownyard-state", "TargetKeyId": "k"})
    kms.add_response("enable_key_rotation", {}, {"KeyId": "k"})


def test_ensure_state_creates_bucket_and_key_in_us_east_1() -> None:
    aws = StubbedAws()
    queue_fresh_state(aws, location=None)
    state = bootstrap.ensure_state(aws.clients)
    assert state == bootstrap.StateInfo(ACCOUNT, REGION, BUCKET, KEY_ARN)
    aws.assert_all_used()


def test_ensure_state_outside_us_east_1_sets_the_location_constraint() -> None:
    aws = StubbedAws("eu-west-1")
    bucket = f"ownyard-state-{ACCOUNT}-eu-west-1"
    queue_caller_identity(aws)
    s3, kms = aws.stub("s3"), aws.stub("kms")
    s3.add_client_error("head_bucket", "404", http_status_code=404)
    s3.add_response(
        "create_bucket",
        {},
        {"Bucket": bucket, "CreateBucketConfiguration": {"LocationConstraint": "eu-west-1"}},
    )
    s3.add_response("head_bucket", WAITER_OK)
    queue_bucket_settings(aws)
    kms.add_response("describe_key", KEY_META)
    state = bootstrap.ensure_state(aws.clients)
    assert state.bucket == bucket
    aws.assert_all_used()


def test_ensure_state_is_idempotent_and_reapplies_bucket_settings() -> None:
    aws = StubbedAws()
    queue_ensure_existing(aws)
    state = bootstrap.ensure_state(aws.clients)
    assert state.bucket == BUCKET
    aws.assert_all_used()  # no create_bucket, create_key or create_alias was queued


def test_ensure_state_tolerates_a_bucket_we_already_own() -> None:
    aws = StubbedAws()
    queue_caller_identity(aws)
    s3 = aws.stub("s3")
    s3.add_client_error("head_bucket", "404", http_status_code=404)
    s3.add_client_error("create_bucket", "BucketAlreadyOwnedByYou", http_status_code=409)
    queue_bucket_settings(aws)
    aws.stub("kms").add_response("describe_key", KEY_META)
    assert bootstrap.ensure_state(aws.clients).bucket == BUCKET
    aws.assert_all_used()


def test_ensure_state_alias_race_discards_the_extra_key() -> None:
    aws = StubbedAws()
    queue_caller_identity(aws)
    aws.stub("s3").add_response("head_bucket", {})
    queue_bucket_settings(aws)
    kms = aws.stub("kms")
    kms.add_client_error("describe_key", "NotFoundException")
    kms.add_response(
        "create_key",
        {"KeyMetadata": {"KeyId": "mine", "Arn": KEY_ARN.replace("1234abcd", "mine0000")}},
    )
    kms.add_client_error("create_alias", "AlreadyExistsException")
    kms.add_response(
        "schedule_key_deletion", {"KeyId": "mine"}, {"KeyId": "mine", "PendingWindowInDays": 7}
    )
    kms.add_response("describe_key", KEY_META)
    assert bootstrap.ensure_state(aws.clients).key_arn == KEY_ARN
    aws.assert_all_used()


def test_identity_is_read_once_and_gives_account_and_arn() -> None:
    aws = StubbedAws()
    queue_caller_identity(aws)  # a second get_caller_identity would raise
    assert aws.clients.identity() == bootstrap.Identity(ACCOUNT, IDENTITY)
    assert aws.clients.identity().arn == IDENTITY
    aws.assert_all_used()


def test_identity_after_find_state_needs_no_second_call() -> None:
    aws = StubbedAws()
    queue_state_missing(aws)
    assert bootstrap.find_state(aws.clients) is None
    assert aws.clients.identity().account_id == ACCOUNT
    aws.assert_all_used()
