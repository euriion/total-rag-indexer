"""로컬 폴더. 시험용이거나 마운트한 저장소를 읽을 때 쓴다."""
from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from ..model import SourceObject


class LocalSource:
    def __init__(self, path: str):
        self.root = Path(path).expanduser().resolve()

    def list(self) -> Iterator[SourceObject]:
        def fail(e: OSError):
            raise e

        if not self.root.is_dir():
            raise FileNotFoundError(f"폴더가 없습니다: {self.root}")
        for folder, _, names in os.walk(self.root, onerror=fail):
            for name in names:
                p = Path(folder, name)
                if p.is_symlink():
                    continue
                st = p.stat()
                yield SourceObject(p.relative_to(self.root).as_posix(), name, f"{st.st_mtime_ns}-{st.st_size}", p.as_uri(),
                                   st.st_size, datetime.fromtimestamp(st.st_mtime, timezone.utc))

    def fetch(self, obj: SourceObject, path: Path) -> None:
        shutil.copyfile(self.root / obj.key, path)
