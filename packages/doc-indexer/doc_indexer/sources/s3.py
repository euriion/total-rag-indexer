"""AWS S3 와 S3 호환 저장소. 키를 주지 않으면 AWS 기본 인증 순서를 따른다."""
from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

import boto3

from ..config import env
from ..model import SourceObject


class S3Source:
    def __init__(self, bucket: str, prefix: str = "", region: str | None = None, endpoint_url: str | None = None,
                 access_key_id_env: str | None = None, secret_access_key_env: str | None = None):
        self.bucket, self.prefix = bucket, prefix
        self.client = boto3.client("s3", region_name=region, endpoint_url=endpoint_url,
                                   aws_access_key_id=env(access_key_id_env),
                                   aws_secret_access_key=env(secret_access_key_env))

    def list(self) -> Iterator[SourceObject]:
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.prefix):
            for o in page.get("Contents", []):
                if not o["Key"].endswith("/"):
                    yield SourceObject(o["Key"], PurePosixPath(o["Key"]).name, o["ETag"].strip('"'),
                                       f"s3://{self.bucket}/{o['Key']}", o["Size"], o["LastModified"])

    def fetch(self, obj: SourceObject, path: Path) -> None:
        r = self.client.get_object(Bucket=self.bucket, Key=obj.key, IfMatch=f'"{obj.version}"')
        with r["Body"] as body, path.open("wb") as f:
            shutil.copyfileobj(body, f, 1 << 20)
