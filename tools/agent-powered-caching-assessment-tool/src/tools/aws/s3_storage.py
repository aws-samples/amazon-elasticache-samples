"""
S3 Storage Manager
Path convention:
  s3://pg-cache-advisor-{account_id}/{host_name}/{database_name}/{job_id}/{phase}/artifact.json
Optional in v1: the local orchestrator writes to the filesystem instead, since
deployment is out of v1 scope. This module exists for the deployed path and for
sharing assessment artifacts.
Bucket ownership. S3 bucket names are global, so a name built from an account id is
guessable: another account could create ``pg-cache-advisor-<your account id>`` first and
grant your account access to it. Assessment artifacts contain schema names and query
text, and they are read back later, so every S3 call here passes ExpectedBucketOwner. If
the bucket belongs to anyone else the call fails and nothing is written or read.
"""
import json
import logging
from typing import Any

from botocore.exceptions import ClientError

from src.tools.aws.credentials import AWSCredentialManager

logger = logging.getLogger(__name__)

BUCKET_PREFIX = "pg-cache-advisor"

# The three pipeline phases, replacing the upstream migration stages
# ("collector", "analysis", "referee", "schema-design").
AGENT_FOLDERS = ["collect", "analyze", "recommend"]


class BucketOwnershipError(RuntimeError):
    """The artifact bucket exists but is not owned by this account, or is not reachable."""


def get_account_id(cred_mgr: AWSCredentialManager) -> str:
    sts = cred_mgr.client("sts")
    return str(sts.get_caller_identity()["Account"])


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _create_bucket(s3: Any, bucket_name: str, region: str) -> None:
    # BucketOwnerEnforced turns ACLs off, so no object can be shared by ACL.
    params: dict[str, Any] = {"Bucket": bucket_name, "ObjectOwnership": "BucketOwnerEnforced"}
    if region != "us-east-1":
        params["CreateBucketConfiguration"] = {"LocationConstraint": region}
    try:
        s3.create_bucket(**params)
        logger.info("Created bucket %s", bucket_name)
    except ClientError as exc:
        if _error_code(exc) == "BucketAlreadyOwnedByYou":
            return  # another run of this tool created it a moment ago
        # BucketAlreadyExists means another account owns the name: do not continue.
        raise


def _harden_bucket(s3: Any, bucket_name: str, owner: str) -> None:
    """Make the bucket private, encrypted, versioned and TLS-only. Safe to repeat."""
    s3.put_public_access_block(
        Bucket=bucket_name,
        ExpectedBucketOwner=owner,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )
    s3.put_bucket_encryption(
        Bucket=bucket_name,
        ExpectedBucketOwner=owner,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    s3.put_bucket_versioning(
        Bucket=bucket_name,
        ExpectedBucketOwner=owner,
        VersioningConfiguration={"Status": "Enabled"},
    )
    partition = getattr(getattr(s3, "meta", None), "partition", None) or "aws"
    arn = f"arn:{partition}:s3:::{bucket_name}"
    s3.put_bucket_policy(
        Bucket=bucket_name,
        ExpectedBucketOwner=owner,
        Policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Sid": "DenyInsecureTransport",
                        "Effect": "Deny",
                        "Principal": "*",
                        "Action": "s3:*",
                        "Resource": [arn, f"{arn}/*"],
                        "Condition": {"Bool": {"aws:SecureTransport": "false"}},
                    }
                ],
            }
        ),
    )


def ensure_bucket(cred_mgr: AWSCredentialManager, account_id: str | None = None) -> str:
    """Return the artifact bucket, creating it if it does not exist.

    Raises BucketOwnershipError if the name is taken by another account.
    """
    if not account_id:
        account_id = get_account_id(cred_mgr)
    bucket_name = f"{BUCKET_PREFIX}-{account_id}"
    s3 = cred_mgr.client("s3")
    try:
        s3.head_bucket(Bucket=bucket_name, ExpectedBucketOwner=account_id)
        logger.info("Bucket %s already exists", bucket_name)
    except ClientError as exc:
        code = _error_code(exc)
        if code in ("404", "NoSuchBucket", "NotFound"):
            _create_bucket(s3, bucket_name, cred_mgr.region)
        elif code in ("403", "AccessDenied", "Forbidden"):
            raise BucketOwnershipError(
                f"Bucket {bucket_name} exists but is not owned by account {account_id} "
                "or is not accessible. Refusing to use it."
            ) from exc
        else:
            raise
    _harden_bucket(s3, bucket_name, account_id)
    return bucket_name


def cluster_name_from_endpoint(endpoint: str) -> str:
    """Extract cluster/instance name from RDS endpoint.

    e.g. 'mydb.cluster-abc123.us-east-1.rds.amazonaws.com' → 'mydb'
    """
    return endpoint.split(".")[0]


def init_storage(
    cred_mgr: AWSCredentialManager, cluster_endpoint: str, database_name: str, job_id: str
) -> dict[str, str]:
    """
    Init storage for a job.
    Path: {cluster_name}/{database_name}/{job_id}/{agent_name}/
    """
    account_id = get_account_id(cred_mgr)
    bucket = ensure_bucket(cred_mgr, account_id)
    cluster_name = cluster_name_from_endpoint(cluster_endpoint)
    prefix = f"{cluster_name}/{database_name}/{job_id}/"
    result = {
        "bucket": bucket,
        "prefix": prefix,
        "cluster_name": cluster_name,
        "account_id": account_id,
    }
    for folder in AGENT_FOLDERS:
        result[f"{folder.replace('-', '_')}_prefix"] = f"{prefix}{folder}/"
    return result


def save_json(
    cred_mgr: AWSCredentialManager,
    bucket: str,
    key: str,
    data: Any,
    expected_owner: str | None = None,
) -> str:
    """Write ``data`` to the bucket. Fails if the bucket is not owned by ``expected_owner``
    (default: the account the credentials belong to)."""
    owner = expected_owner or get_account_id(cred_mgr)
    s3 = cred_mgr.client("s3")
    body = json.dumps(data, default=str, indent=2)
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=body.encode(),
        ContentType="application/json",
        ExpectedBucketOwner=owner,
    )
    return f"s3://{bucket}/{key}"


def load_json(
    cred_mgr: AWSCredentialManager,
    bucket: str,
    key: str,
    expected_owner: str | None = None,
) -> Any:
    """Read a JSON object. Fails if the bucket is not owned by ``expected_owner``
    (default: the account the credentials belong to)."""
    owner = expected_owner or get_account_id(cred_mgr)
    s3 = cred_mgr.client("s3")
    resp = s3.get_object(Bucket=bucket, Key=key, ExpectedBucketOwner=owner)
    return json.loads(resp["Body"].read().decode())
