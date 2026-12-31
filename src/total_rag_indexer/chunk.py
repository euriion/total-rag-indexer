"""변환 모듈과 청킹 패키지(layout_chunker)를 잇는다.

doc, ppt, xls, hwp 는 신형으로 바꾼 뒤 청킹하고, 나머지는 원본을 바로 청킹한다.
청킹 패키지는 새 버전으로 통째로 바꿔 끼우므로 고치지 않는다. 필요한 보정은 모두 이 파일에 둔다.
"""

from __future__ import annotations

import json
import shutil
import time
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from layout_chunker import ChunkConfig, Chunker, parse

from .convert import ConversionResult, convert_file

_IMAGE_MAGIC = {b"\xff\xd8\xff": "jpg", b"\x89PNG\r\n\x1a\n": "png"}
_IWORK = {"pages", "numbers", "key"}
_PLAIN = {"txt", "md"}  # 내용만으로는 구분할 수 없어 확장자를 믿는 형식


@dataclass
class ChunkingResult:
    source: str
    status: str  # chunked, empty(읽었지만 청크가 0개), unsupported, failed
    source_format: str
    parsed_file: str | None = None  # 실제로 청킹한 파일. 변환한 문서면 변환 결과
    parser: str | None = None
    output: str | None = None  # 청크 파일(jsonl)
    chunks: int = 0
    max_tokens: int = 0
    blocks: dict[str, int] = field(default_factory=dict)  # 종류별 블록 수 (heading, table, text ...)
    heading_levels: dict[int, int] = field(default_factory=dict)  # 제목 단계별 개수
    pages: list[dict] = field(default_factory=list)  # pdf 와 이미지의 쪽별 기록 (엔진, 의심한 이유, 확인 필요 여부)
    conversion: ConversionResult | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    seconds: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def chunk_document(
    source: Path | str,
    out_dir: Path | str,
    config: ChunkConfig | None = None,
    engine: Any | None = None,
    timeout: float = 120.0,
    chunker: Chunker | None = None,
) -> ChunkingResult:
    """파일 하나를 청킹해 out_dir/chunks 에 저장한다. 실패는 예외 대신 status 로 알린다.

    engine 은 pdf 와 이미지를 읽는 엔진이다. 주지 않으면 PaddleOCR 을 쓰며 Document AI 로는 넘어가지 않는다.
    timeout 은 변환 단계에만 적용된다. 여러 문서를 처리할 때는 chunker 를 넘겨 다시 쓰면 빠르다.
    """
    source, out_dir = Path(source), Path(out_dir)
    started = time.monotonic()
    conversion = convert_file(source, out_dir / "converted", timeout)
    result = ChunkingResult(str(source), "failed", conversion.source_format, conversion=conversion)
    result.warnings += conversion.warnings
    try:
        kind = _kind_to_parse(source, conversion)
        if conversion.status == "failed":
            result.error = conversion.error
        elif kind is None:
            result.status, result.error = "unsupported", f"지원하지 않는 형식입니다: {conversion.source_format}"
        else:
            result.source_format = conversion.source_format if conversion.output else kind
            if conversion.status == "unsupported":
                result.warnings.clear()  # txt, png 는 변환 단계가 몰라볼 뿐 이상한 파일이 아니다
            path = _with_extension(Path(conversion.output or source), kind, conversion, out_dir / "converted")
            result.parsed_file = str(path)
            document = parse(path, engine)
            document.source = str(source)  # 청크의 출처는 변환 결과가 아니라 원본이어야 한다
            result.parser = document.parser
            result.warnings += document.warnings
            result.blocks = dict(Counter(b.kind for b in document.blocks))
            result.heading_levels = dict(sorted(Counter(b.level for b in document.blocks if b.kind == "heading").items()))
            result.pages = [asdict(page) for page in document.pages]
            chunks = (chunker or Chunker(config)).chunk(document)
            result.chunks = len(chunks)
            result.max_tokens = max((c.token_count for c in chunks), default=0)
            result.output = str(_write(chunks, source, conversion, out_dir / "chunks"))
            result.status = "chunked" if chunks else "empty"
            if not chunks:
                result.warnings.append("청크가 하나도 없습니다")
    except Exception as error:  # 파서마다 예외 종류가 달라 한곳에서 받는다. 문서 하나 때문에 전체가 멈추면 안 된다
        result.status, result.error = "failed", f"{type(error).__name__}: {error}"[:1000]
    result.seconds = round(time.monotonic() - started, 2)
    return result


def _kind_to_parse(source: Path, conversion: ConversionResult) -> str | None:
    """청킹 패키지에 넘길 형식. 패키지는 확장자로 형식을 정하므로 실제 내용에 맞는 이름을 정해 준다."""
    if conversion.output_format:
        return conversion.output_format
    extension = source.suffix.lower().lstrip(".")
    if conversion.source_format in ("pdf", "html"):
        return conversion.source_format
    if conversion.source_format == "iwork":
        return extension if extension in _IWORK else None
    with open(source, "rb") as f:
        head = f.read(8)
    for magic, kind in _IMAGE_MAGIC.items():
        if head.startswith(magic):
            return kind
    return extension if extension in _PLAIN else None


def _with_extension(path: Path, kind: str, conversion: ConversionResult, folder: Path) -> Path:
    """확장자가 실제 형식과 다르면(예: 이름만 .hwp 인 hwpx) 맞는 확장자로 복사해 넘긴다."""
    same = {"jpg": {"jpg", "jpeg"}, "html": {"html", "htm"}}.get(kind, {kind})
    if path.suffix.lower().lstrip(".") in same:
        return path
    folder.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copyfile(path, folder / f"{_stem(path)}.{conversion.source_sha256[:8]}.{kind}"))


def _stem(path: Path) -> str:
    return unicodedata.normalize("NFC", path.stem)  # 맥은 한글 이름을 자모로 풀어 돌려준다


def _write(chunks: list, source: Path, conversion: ConversionResult, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{_stem(source)}.{conversion.source_sha256[:8]}.jsonl"
    partial = target.with_name(target.name + ".partial")
    with open(partial, "w", encoding="utf-8") as f:
        for chunk in chunks:
            f.write(json.dumps(chunk.to_dict(), ensure_ascii=False) + "\n")
    partial.replace(target)
    return target
