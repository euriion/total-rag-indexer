"""변경 추적으로 지운 글이 본문에 남아 있는 hwp 를 찾는다.

hwp2hwpx 는 삭제 표시(문단 영역 태그)를 옮기지 않으므로, 이런 hwp 를 변환하면 지운 글이
hwpx 에 보통 글로 들어간다. 변환 전에 이 검사를 불러 경고를 남긴다. 원본은 읽기만 한다.

    warning = deletion_warning("보고서.hwp")   # 문제가 없으면 None

명령으로도 쓸 수 있다: python -m total_rag_indexer.convert.hwp_deletions 파일.hwp ...
필요한 패키지: olefile (BSD)
"""
from __future__ import annotations

import struct
import sys
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import olefile

_COMPRESSED, _ENCRYPTED, _DISTRIBUTION, _TRACKED = 1 << 0, 1 << 1, 1 << 2, 1 << 14
_PARA_HEADER, _PARA_TEXT, _RANGE_TAG, _TRACK_CHANGE = 0x42, 0x43, 0x46, 0x60
_DELETE = 0x11  # 영역 태그와 변경 기록에서 '삭제'
_WIDE = {*range(1, 10), 11, 12, *range(14, 24)}  # 글자 8개 자리를 차지하는 제어 문자
_OBJECT = {11}  # 표, 그림, 글상자


@dataclass
class TrackedDeletions:
    tracked: bool = False  # 변경 추적 문서인가 (FileHeader 플래그)
    recorded: int = 0  # 변경 기록에 있는 삭제의 수
    in_body: int = 0  # 본문에 삭제 표시가 남은 구간의 수. 0 이 아니면 변환 때 지운 글이 샌다
    texts: list[str] = field(default_factory=list)  # 그 구간의 글
    objects: int = 0  # 지운 구간에 든 표, 그림, 글상자의 수
    unchecked: str = ""  # 끝까지 검사하지 못한 이유


def _records(data: bytes) -> Iterator[tuple[int, int, bytes]]:
    i = 0
    while i + 4 <= len(data):
        head = struct.unpack_from("<I", data, i)[0]
        i += 4
        size = head >> 20
        if size == 0xFFF:
            if i + 4 > len(data):
                raise ValueError("레코드가 잘렸습니다")
            size = struct.unpack_from("<I", data, i)[0]
            i += 4
        if i + size > len(data):
            raise ValueError("레코드가 잘렸습니다")
        yield head & 0x3FF, head >> 10 & 0x3FF, data[i : i + size]
        i += size


def _slice(text: bytes, start: int, end: int) -> tuple[str, int]:
    """[start, end) 자리의 글과 개체 수. 자리는 UTF-16 단위이고 제어 문자는 8자리를 차지한다."""
    out, objects, i, n = bytearray(), 0, 0, len(text) // 2
    while i < min(end, n):
        code = struct.unpack_from("<H", text, i * 2)[0]
        inside = i >= start
        if code in _WIDE:
            objects += inside and code in _OBJECT
            if inside and code == 9:
                out += b"\t\0"
            i += 8
            continue
        if inside:
            if code >= 32:
                out += text[i * 2 : i * 2 + 2]
            elif code in (10, 30, 31):
                out += b" \0"
        i += 1
    return out.decode("utf-16-le", "replace"), objects


def _scan_section(data: bytes, result: TrackedDeletions) -> None:
    texts: dict[int, bytes] = {}  # 문단 단계별 글. 표 칸의 문단은 바깥 문단 안에 끼어 있다
    for tag, level, body in _records(data):
        if tag == _PARA_HEADER:
            texts[level + 1] = b""
        elif tag == _PARA_TEXT:
            texts[level] = body
        elif tag == _RANGE_TAG:
            for at in range(0, len(body) - 11, 12):
                start, end, kind = struct.unpack_from("<III", body, at)
                if kind >> 24 != _DELETE or end <= start:
                    continue
                text, objects = _slice(texts.get(level, b""), start, end)
                if not text.strip() and not objects:
                    continue  # 구역 정의 같은 제어 문자나 빈칸만 지운 자리는 새어 나갈 글이 없다
                result.in_body += 1
                result.objects += objects
                if text.strip():
                    result.texts.append(text.strip())


def find_tracked_deletions(path: str | Path) -> TrackedDeletions:
    """손상된 파일에서도 예외를 내지 않고 unchecked 에 이유를 남긴다."""
    result = TrackedDeletions()
    try:
        return _find(path, result)
    except Exception as e:  # olefile 은 손상 종류마다 다른 예외를 낸다
        result.unchecked = f"파일을 읽지 못했습니다: {type(e).__name__}"
        return result


def _find(path: str | Path, result: TrackedDeletions) -> TrackedDeletions:
    if not olefile.isOleFile(str(path)):
        result.unchecked = "HWP 5.x 문서가 아닙니다"  # HWP 3.0 등
        return result
    with olefile.OleFileIO(str(path)) as ole:
        if not ole.exists("FileHeader"):
            result.unchecked = "HWP 5.x 문서가 아닙니다"
            return result
        flags = struct.unpack_from("<I", ole.openstream("FileHeader").read(), 36)[0]
        result.tracked = bool(flags & _TRACKED)
        if flags & (_ENCRYPTED | _DISTRIBUTION):
            result.unchecked = "암호가 걸렸거나 배포용으로 저장된 문서입니다"
            return result

        def read(*name: str) -> bytes:
            data = ole.openstream(list(name)).read()
            return zlib.decompressobj(-15).decompress(data) if flags & _COMPRESSED else data

        try:
            result.recorded = sum(
                tag == _TRACK_CHANGE and len(body) >= 4 and struct.unpack_from("<I", body)[0] == _DELETE
                for tag, _, body in _records(read("DocInfo"))
            )
            # 플래그가 꺼져 있어도 삭제 표시가 남았을 수 있어 본문은 항상 본다.
            for name in ole.listdir():
                if len(name) == 2 and name[0] == "BodyText":
                    _scan_section(read(*name), result)
        except (ValueError, zlib.error, struct.error, OSError) as e:
            result.unchecked = f"본문을 끝까지 읽지 못했습니다: {e}"
    return result


def deletion_warning(path: str | Path) -> str | None:
    """manifest 의 warnings 에 넣을 한 줄. 지운 글 자체는 비밀일 수 있어 넣지 않는다."""
    r = find_tracked_deletions(path)
    if r.in_body:
        return f"변경 추적으로 지운 내용 {r.in_body}곳이 변환 결과에 보통 글로 들어갈 수 있습니다. 한글에서 변경 내용을 모두 적용한 뒤 다시 변환하세요"
    if r.tracked and r.unchecked:
        return f"변경 추적 문서이지만 지운 글이 남았는지 확인하지 못했습니다: {r.unchecked}"
    return None


if __name__ == "__main__":
    for f in sys.argv[1:]:
        r = find_tracked_deletions(f)
        print(f"{f}\t변경추적={r.tracked}\t삭제기록={r.recorded}\t본문에남음={r.in_body}\t개체={r.objects}\t{r.unchecked}")
