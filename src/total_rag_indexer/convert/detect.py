"""파일 내용으로 실제 문서 형식을 알아낸다.

확장자는 믿지 않는다. 예를 들어 사내 시스템이 내려주는 .xls 는 속이 HTML 표인 경우가 흔하다.
"""

from __future__ import annotations

import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path

import olefile


@dataclass(frozen=True)
class Detected:
    kind: str  # doc, ppt, xls, hwp, hwp3, docx, pptx, xlsx, hwpx, iwork, pdf, rtf, html, unknown
    encrypted: bool = False
    tracked_changes: bool = False  # hwp 의 변경 추적. 지운 글이 변환 결과에 일반 글로 남을 수 있다


def detect(path: Path) -> Detected:
    with open(path, "rb") as f:
        head = f.read(4096)
    if head.startswith(olefile.MAGIC):
        return _detect_ole(path)
    if head.startswith(b"HWP Document File V3"):
        return Detected("hwp3")
    if head.startswith(b"PK"):
        return _detect_zip(path)
    if head.startswith(b"%PDF"):
        return Detected("pdf")
    if head.lstrip().startswith(b"{\\rtf"):
        return Detected("rtf")
    if _looks_like_html(head):
        return Detected("html")
    return Detected("unknown")


# ── OLE 컨테이너 (doc, ppt, xls, hwp 가 모두 쓰는 옛 보관 형식) ──


def _detect_ole(path: Path) -> Detected:
    try:
        ole = olefile.OleFileIO(str(path))
    except Exception:  # 손상된 파일은 olefile 이 여러 종류의 예외를 던진다
        return Detected("unknown")
    with ole:
        if ole.exists("FileHeader"):
            header = ole.openstream("FileHeader").read(40)
            if header.startswith(b"HWP Document File"):
                flags = struct.unpack_from("<I", header, 36)[0]
                # bit 1: 암호 설정, bit 14: 변경 추적
                return Detected("hwp", encrypted=bool(flags & 0x2), tracked_changes=bool(flags & 0x4000))
        if ole.exists("EncryptedPackage"):  # 암호가 걸린 docx/pptx/xlsx
            return Detected("unknown", encrypted=True)
        if ole.exists("WordDocument"):
            fib = ole.openstream("WordDocument").read(12)
            return Detected("doc", encrypted=len(fib) == 12 and bool(fib[11] & 0x01))
        if ole.exists("PowerPoint Document"):
            return Detected("ppt", encrypted=_ppt_encrypted(ole))
        for name in ("Workbook", "Book"):
            if ole.exists(name):
                return Detected("xls", encrypted=_xls_encrypted(ole.openstream(name).read(65536)))
    return Detected("unknown")


def _ppt_encrypted(ole: olefile.OleFileIO) -> bool:
    if not ole.exists("Current User"):
        return False
    data = ole.openstream("Current User").read(16)
    return len(data) == 16 and struct.unpack_from("<I", data, 12)[0] == 0xF3D1C4DF


def _xls_encrypted(data: bytes) -> bool:
    """첫 구역(EOF 레코드 전)에 FILEPASS 레코드가 있으면 암호가 걸린 파일이다."""
    pos = 0
    while pos + 4 <= len(data):
        record, size = struct.unpack_from("<HH", data, pos)
        if record == 0x2F:
            return True
        if record == 0x0A:
            return False
        pos += 4 + size
    return False


# ── ZIP 컨테이너 (신형 오피스, hwpx, 맥 iWork) ──


def _detect_zip(path: Path) -> Detected:
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if "mimetype" in names and z.read("mimetype").strip() == b"application/hwp+zip":
                # 암호를 걸거나 배포용으로 저장한 hwpx 는 본문이 암호화되어 있다
                manifest = z.read("META-INF/manifest.xml") if "META-INF/manifest.xml" in names else b""
                return Detected("hwpx", encrypted=b"encryption-data" in manifest)
    except (zipfile.BadZipFile, OSError):
        return Detected("unknown")
    for prefix, kind in (("word/", "docx"), ("ppt/", "pptx"), ("xl/", "xlsx")):
        if any(n.startswith(prefix) for n in names):
            return Detected(kind)
    if any(n.endswith(".iwa") or n.rsplit("/", 1)[-1] in ("index.xml", "index.apxl", "Index.zip") for n in names):
        return Detected("iwork")
    return Detected("unknown")


def _looks_like_html(head: bytes) -> bool:
    text = head.replace(b"\x00", b"").lower()  # UTF-16 도 대강 읽히게 한다
    return any(tag in text for tag in (b"<html", b"<!doctype html", b"<table"))
