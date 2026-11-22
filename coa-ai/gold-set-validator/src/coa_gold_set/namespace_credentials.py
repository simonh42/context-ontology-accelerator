# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Namespace-bound AWS credentials for the gold-set task.

The task role can do one thing: assume the gold-set data role with a
``coa-gold-set-namespace`` session tag. The data role's grants on source
credential secrets are conditioned on that tag matching the secret's
``<prefix>:namespace`` tag, so a run can read (and, for the confirmation,
re-tag) only secrets already bound to the namespace whose proposal it checks.
That is the same binding the serve runtime gets from each secret's resource
policy, without an identity grant that would bypass it.

:func:`install` points the process (and every child it starts, including the
checker kiro-cli runs) at an AWS config profile whose ``credential_process`` is
this module, so botocore refreshes the chained credentials before they expire
(role chaining caps a session at one hour; a run can take longer).
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

SESSION_TAG = "coa-gold-set-namespace"
PROFILE = "gold-set-namespace"


def install(role_arn: str, namespace: str, region: str) -> Path:
    """Write the AWS config and select its profile for this process and its children."""
    config_dir = Path(tempfile.mkdtemp(prefix="gold-set-aws-"))
    command = shlex.join([sys.executable, "-m", "coa_gold_set.namespace_credentials", role_arn, namespace, region])
    config = config_dir / "config"
    config.write_text(f"[profile {PROFILE}]\nregion = {region}\ncredential_process = {command}\n", encoding="utf-8")
    config.chmod(0o600)
    os.environ["AWS_CONFIG_FILE"] = str(config)
    os.environ["AWS_PROFILE"] = PROFILE
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        os.environ.pop(name, None)
    import boto3

    boto3.DEFAULT_SESSION = None  # rebuilt from the profile on next use
    return config


def credentials(role_arn: str, namespace: str, region: str) -> dict[str, object]:
    """Assume the data role from the task role's own (container) credentials."""
    import boto3
    from botocore.credentials import ContainerProvider

    base = ContainerProvider().load()
    if base is None:
        raise RuntimeError("no task-role credentials (AWS_CONTAINER_CREDENTIALS_* is unset)")
    frozen = base.get_frozen_credentials()
    sts = boto3.client(
        "sts",
        region_name=region,
        aws_access_key_id=frozen.access_key,
        aws_secret_access_key=frozen.secret_key,
        aws_session_token=frozen.token,
    )
    resp = sts.assume_role(
        RoleArn=role_arn,
        RoleSessionName=f"gold-set-{namespace}"[:64],
        DurationSeconds=3600,
        Tags=[{"Key": SESSION_TAG, "Value": namespace}],
    )
    c = resp["Credentials"]
    return {
        "Version": 1,
        "AccessKeyId": c["AccessKeyId"],
        "SecretAccessKey": c["SecretAccessKey"],
        "SessionToken": c["SessionToken"],
        "Expiration": c["Expiration"].isoformat(),
    }


def main(argv: list[str] | None = None) -> int:
    """``credential_process`` entry point: ``<role_arn> <namespace> <region>``."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        print("usage: python -m coa_gold_set.namespace_credentials ROLE_ARN NAMESPACE REGION", file=sys.stderr)
        return 2
    # The profile must not apply to the call that produces it.
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_CONFIG_FILE"):
        os.environ.pop(name, None)
    print(json.dumps(credentials(*args)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
