import os
from typing import Any

import boto3
from botocore.config import Config

ENDPOINT = "https://storage.yandexcloud.net"
REGION = "ru-central1"


def make_client() -> Any:
    return boto3.client(
        "s3",
        endpoint_url=ENDPOINT,
        region_name=REGION,
        aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"],
        config=Config(signature_version="s3v4"),
    )


def objects(s3: Any, bucket: str, prefix: str) -> list[dict[str, Any]]:
    result = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        result.extend(page.get("Contents", []))
    return result


def read_text(s3: Any, bucket: str, key: str) -> str:
    response = s3.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    try:
        return body.read().decode("utf-8")
    finally:
        body.close()


def delete_keys(s3: Any, bucket: str, keys: list[str]) -> None:
    for offset in range(0, len(keys), 1000):
        batch = keys[offset:offset + 1000]
        if not batch:
            continue
        response = s3.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
        )
        if response.get("Errors"):
            raise RuntimeError("Object Storage delete failed")
