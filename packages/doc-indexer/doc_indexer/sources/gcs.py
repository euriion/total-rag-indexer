"""Google Cloud Storage. 인증은 ADC(서비스 계정)를 쓴다."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from google.cloud import storage

from ..model import SourceObject


class GCSSource:
    def __init__(self, bucket: str, prefix: str = "", project: str | None = None):
        self.bucket, self.prefix = bucket, prefix
        self.client = storage.Client(project=project)

    def list(self) -> Iterator[SourceObject]:
        for b in self.client.list_blobs(self.bucket, prefix=self.prefix or None):
            if not b.name.endswith("/"):
                yield SourceObject(b.name, PurePosixPath(b.name).name, str(b.generation), f"gs://{self.bucket}/{b.name}",
                                   b.size, b.updated)

    def fetch(self, obj: SourceObject, path: Path) -> None:
        # 목록에서 본 세대를 그대로 받는다. 그 사이 바뀌었으면 404 가 나고 다음 scan 뒤에 다시 처리된다.
        self.client.bucket(self.bucket).blob(obj.key, generation=int(obj.version)).download_to_filename(str(path))
