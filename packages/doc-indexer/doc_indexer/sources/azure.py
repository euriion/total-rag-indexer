"""Azure Blob Storage. 키를 주지 않으면 DefaultAzureCredential(관리 ID 등)을 쓴다."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from azure.core import MatchConditions
from azure.storage.blob import BlobServiceClient

from ..config import env
from ..model import SourceObject


class AzureBlobSource:
    def __init__(self, container: str, prefix: str = "", account_url: str | None = None,
                 account_key_env: str | None = None, connection_string_env: str | None = None):
        if connection_string_env:
            service = BlobServiceClient.from_connection_string(env(connection_string_env))
        elif account_url:
            credential = env(account_key_env)
            if credential is None:
                from azure.identity import DefaultAzureCredential

                credential = DefaultAzureCredential()
            service = BlobServiceClient(account_url, credential=credential)
        else:
            raise TypeError("account_url 또는 connection_string_env 가 필요합니다")
        self.prefix = prefix
        self.container = service.get_container_client(container)

    def list(self) -> Iterator[SourceObject]:
        for b in self.container.list_blobs(name_starts_with=self.prefix or None, include=["metadata"]):
            if b.name.endswith("/") or (b.metadata or {}).get("hdi_isfolder") == "true":  # Data Lake 의 폴더 표시
                continue
            yield SourceObject(b.name, PurePosixPath(b.name).name, b.etag.strip('"'),
                               f"{self.container.url}/{b.name}".split("?")[0], b.size, b.last_modified)

    def fetch(self, obj: SourceObject, path: Path) -> None:
        d = self.container.download_blob(obj.key, etag=f'"{obj.version}"', match_condition=MatchConditions.IfNotModified)
        with path.open("wb") as f:
            d.readinto(f)
