"""S3 artifact storage: the bucket name is guessable, so every call must prove ownership.

No test reaches AWS. The S3 and STS clients are fakes that record their calls.
"""
import io
import json

import pytest
from botocore.exceptions import ClientError

from src.tools.aws import s3_storage
from src.tools.aws.s3_storage import BucketOwnershipError

ACCOUNT = "111122223333"
BUCKET = f"pg-cache-advisor-{ACCOUNT}"


def client_error(code: str, op: str = "HeadBucket") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


class FakeS3:
    def __init__(self, head_error: ClientError | None = None,
                 create_error: ClientError | None = None):
        self.head_error = head_error
        self.create_error = create_error
        self.calls: list[tuple[str, dict]] = []

    def _record(self, name: str, kwargs: dict) -> None:
        self.calls.append((name, kwargs))

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]

    def kwargs(self, name: str) -> dict:
        return next(k for n, k in self.calls if n == name)

    def head_bucket(self, **kw):
        self._record("head_bucket", kw)
        if self.head_error:
            raise self.head_error

    def create_bucket(self, **kw):
        self._record("create_bucket", kw)
        if self.create_error:
            raise self.create_error

    def put_public_access_block(self, **kw):
        self._record("put_public_access_block", kw)

    def put_bucket_encryption(self, **kw):
        self._record("put_bucket_encryption", kw)

    def put_bucket_versioning(self, **kw):
        self._record("put_bucket_versioning", kw)

    def put_bucket_policy(self, **kw):
        self._record("put_bucket_policy", kw)

    def put_object(self, **kw):
        self._record("put_object", kw)

    def get_object(self, **kw):
        self._record("get_object", kw)
        return {"Body": io.BytesIO(b'{"ok": true}')}


class FakeSts:
    def get_caller_identity(self):
        return {"Account": ACCOUNT}


class FakeCreds:
    def __init__(self, s3: FakeS3, region: str = "us-east-1"):
        self.s3 = s3
        self.region = region

    def client(self, service: str):
        return {"s3": self.s3, "sts": FakeSts()}[service]


def test_name_is_still_derived_from_the_account():
    s3 = FakeS3()
    assert s3_storage.ensure_bucket(FakeCreds(s3), ACCOUNT) == BUCKET


def test_new_bucket_is_created_private_and_hardened():
    s3 = FakeS3(head_error=client_error("404"))
    s3_storage.ensure_bucket(FakeCreds(s3, "eu-west-1"), ACCOUNT)

    create = s3.kwargs("create_bucket")
    assert create["ObjectOwnership"] == "BucketOwnerEnforced"
    assert create["CreateBucketConfiguration"] == {"LocationConstraint": "eu-west-1"}

    pab = s3.kwargs("put_public_access_block")["PublicAccessBlockConfiguration"]
    assert pab == {
        "BlockPublicAcls": True, "IgnorePublicAcls": True,
        "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
    }
    assert s3.kwargs("put_bucket_versioning")["VersioningConfiguration"] == {"Status": "Enabled"}
    rule = s3.kwargs("put_bucket_encryption")["ServerSideEncryptionConfiguration"]["Rules"][0]
    assert rule["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"

    policy = json.loads(s3.kwargs("put_bucket_policy")["Policy"])
    (stmt,) = policy["Statement"]
    assert stmt["Effect"] == "Deny"
    assert stmt["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    assert f"arn:aws:s3:::{BUCKET}/*" in stmt["Resource"]


def test_us_east_1_create_has_no_location_constraint():
    s3 = FakeS3(head_error=client_error("404"))
    s3_storage.ensure_bucket(FakeCreds(s3, "us-east-1"), ACCOUNT)
    assert "CreateBucketConfiguration" not in s3.kwargs("create_bucket")


def test_every_bucket_level_call_passes_the_expected_owner():
    s3 = FakeS3(head_error=client_error("404"))
    s3_storage.ensure_bucket(FakeCreds(s3), ACCOUNT)
    for name, kw in s3.calls:
        if name != "create_bucket":  # CreateBucket has no such parameter
            assert kw["ExpectedBucketOwner"] == ACCOUNT, name


def test_existing_owned_bucket_is_reused_and_rechecked_not_recreated():
    s3 = FakeS3()
    s3_storage.ensure_bucket(FakeCreds(s3), ACCOUNT)
    assert "create_bucket" not in s3.names()
    assert s3.kwargs("head_bucket")["ExpectedBucketOwner"] == ACCOUNT
    # hardening is repeated, so a bucket left half-configured is repaired
    assert "put_public_access_block" in s3.names()


def test_bucket_owned_by_someone_else_is_refused():
    """The attack: another account made the name first and granted this one access."""
    s3 = FakeS3(head_error=client_error("403"))
    with pytest.raises(BucketOwnershipError):
        s3_storage.ensure_bucket(FakeCreds(s3), ACCOUNT)
    assert s3.names() == ["head_bucket"]  # no create, no policy change, no write


def test_unexpected_head_error_is_not_treated_as_missing():
    s3 = FakeS3(head_error=client_error("500"))
    with pytest.raises(ClientError):
        s3_storage.ensure_bucket(FakeCreds(s3), ACCOUNT)
    assert "create_bucket" not in s3.names()


def test_name_taken_by_another_account_at_create_time_stops():
    s3 = FakeS3(head_error=client_error("404"),
                create_error=client_error("BucketAlreadyExists", "CreateBucket"))
    with pytest.raises(ClientError):
        s3_storage.ensure_bucket(FakeCreds(s3), ACCOUNT)
    assert "put_bucket_policy" not in s3.names()


def test_losing_a_create_race_with_ourselves_is_fine():
    s3 = FakeS3(head_error=client_error("404"),
                create_error=client_error("BucketAlreadyOwnedByYou", "CreateBucket"))
    assert s3_storage.ensure_bucket(FakeCreds(s3), ACCOUNT) == BUCKET
    assert "put_public_access_block" in s3.names()


def test_account_is_looked_up_when_not_given():
    s3 = FakeS3()
    assert s3_storage.ensure_bucket(FakeCreds(s3)) == BUCKET


def test_save_json_passes_the_expected_owner():
    s3 = FakeS3()
    uri = s3_storage.save_json(FakeCreds(s3), BUCKET, "a/b.json", {"x": 1})
    assert uri == f"s3://{BUCKET}/a/b.json"
    assert s3.kwargs("put_object")["ExpectedBucketOwner"] == ACCOUNT


def test_load_json_passes_the_expected_owner():
    s3 = FakeS3()
    assert s3_storage.load_json(FakeCreds(s3), BUCKET, "a/b.json") == {"ok": True}
    assert s3.kwargs("get_object")["ExpectedBucketOwner"] == ACCOUNT


def test_explicit_owner_overrides_the_lookup():
    s3 = FakeS3()
    s3_storage.save_json(FakeCreds(s3), BUCKET, "k", {}, expected_owner="999999999999")
    assert s3.kwargs("put_object")["ExpectedBucketOwner"] == "999999999999"


def test_init_storage_returns_the_account_and_layout():
    s3 = FakeS3()
    out = s3_storage.init_storage(FakeCreds(s3), "mydb.cluster-x.us-east-1.rds.amazonaws.com",
                                  "app", "job1")
    assert out["bucket"] == BUCKET
    assert out["account_id"] == ACCOUNT
    assert out["prefix"] == "mydb/app/job1/"
    assert out["collect_prefix"] == "mydb/app/job1/collect/"
