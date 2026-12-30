"""Google Drive 폴더. ADC 의 서비스 계정에 폴더를 공유해 두어야 한다. 읽기 권한만 요청한다."""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import google.auth
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload

from ..model import PermanentError, SourceObject

_OOXML = "application/vnd.openxmlformats-officedocument."
# Google 문서는 파일이 아니라서 Office 형식으로 내보내 받는다.
EXPORT = {
    "application/vnd.google-apps.document": (_OOXML + "wordprocessingml.document", ".docx"),
    "application/vnd.google-apps.spreadsheet": (_OOXML + "spreadsheetml.sheet", ".xlsx"),
    "application/vnd.google-apps.presentation": (_OOXML + "presentationml.presentation", ".pptx"),
}
_FOLDER = "application/vnd.google-apps.folder"
_FIELDS = ("nextPageToken, incompleteSearch, files(id, name, mimeType, modifiedTime, md5Checksum, size, webViewLink, "
           "capabilities(canDownload))")


class GoogleDriveSource:
    def __init__(self, folder_id: str, service: Any = None):
        self.folder_id = folder_id
        if service is None:
            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
            service = build("drive", "v3", credentials=creds, cache_discovery=False)
        self.files = service.files()

    def list(self) -> Iterator[SourceObject]:
        folders, seen = [self.folder_id], {self.folder_id}
        # 권한이 없는 폴더도 빈 목록으로 보이므로 먼저 읽을 수 있는지 확인한다.
        self.files.get(fileId=self.folder_id, fields="id", supportsAllDrives=True).execute(num_retries=5)
        while folders:
            parent, token = folders.pop(), None
            while True:
                r = self.files.list(
                    q=f"'{parent}' in parents and trashed = false", fields=_FIELDS, pageSize=1000, pageToken=token,
                    supportsAllDrives=True, includeItemsFromAllDrives=True).execute(num_retries=5)
                if r.get("incompleteSearch"):
                    raise RuntimeError("Google Drive 가 목록을 일부만 돌려주었습니다")
                for f in r.get("files", []):
                    mime = f["mimeType"]
                    if mime == _FOLDER:
                        if f["id"] not in seen:
                            seen.add(f["id"])
                            folders.append(f["id"])
                        continue
                    if mime.startswith("application/vnd.google-apps.") and mime not in EXPORT:
                        continue  # 바로가기, 설문지, 그림 등
                    export, ext = EXPORT.get(mime, (None, ""))
                    yield SourceObject(
                        f["id"], f["name"] + ext, f.get("md5Checksum") or f["modifiedTime"], f.get("webViewLink", ""),
                        int(f["size"]) if "size" in f and not export else None,
                        datetime.fromisoformat(f["modifiedTime"].replace("Z", "+00:00")),
                        {"export": export, "can_download": f.get("capabilities", {}).get("canDownload", True)})
                token = r.get("nextPageToken")
                if not token:
                    break

    def fetch(self, obj: SourceObject, path: Path) -> None:
        if not obj.extra.get("can_download", True):
            raise PermanentError("소유자가 다운로드를 막아 둔 파일입니다")
        if export := obj.extra.get("export"):
            req = self.files.export_media(fileId=obj.key, mimeType=export)
        else:
            req = self.files.get_media(fileId=obj.key, supportsAllDrives=True)
        try:
            with path.open("wb") as f:
                dl, done = MediaIoBaseDownload(f, req, chunksize=8 << 20), False
                while not done:
                    _, done = dl.next_chunk(num_retries=5)
        except HttpError as e:
            if "exportSizeLimitExceeded" in str(e.content):
                raise PermanentError("Google 문서를 내보낼 수 있는 크기를 넘었습니다") from e
            raise
