"""파일 하나를 읽어 청크로 만드는 진입점."""
from __future__ import annotations

from pathlib import Path

from .chunker import Chunk, ChunkConfig, Chunker
from .engines import LayoutEngine, create_engine
from .headings import assign_levels, promote_boxed_titles, promote_by_style, promote_strong_markers
from .model import Document

DOCLING_EXT = {".docx", ".pptx", ".xlsx", ".html", ".htm", ".md", ".pages", ".numbers", ".key"}
IMAGE_EXT = {".pdf", ".jpg", ".jpeg", ".png"}
LEGACY_EXT = {".doc": ".docx", ".ppt": ".pptx", ".xls": ".xlsx", ".hwp": ".hwpx"}


_default_engine: LayoutEngine | None = None


def _paddle() -> LayoutEngine:
    global _default_engine
    if _default_engine is None:
        _default_engine = create_engine("paddle")
    return _default_engine


def parse(path: str | Path, engine: LayoutEngine | None = None) -> Document:
    """문서를 읽고 모든 제목에 단계를 매긴다. engine 을 주지 않으면 PaddleOCR 을 쓴다.

    engine 은 pdf, 이미지, 그리고 그림으로만 된 pptx 슬라이드를 읽는 데 쓴다.
    """
    ext = Path(path).suffix.lower()
    if ext in LEGACY_EXT:
        raise ValueError(f"{ext} 는 먼저 {LEGACY_EXT[ext]} 로 변환해야 합니다")
    if ext in IMAGE_EXT:
        doc = (engine or _paddle()).parse(path)
    elif ext == ".hwpx":
        from .readers.hwpx import read_hwpx

        doc = read_hwpx(path)
    elif ext == ".txt":
        from .readers.text import read_text

        doc = read_text(path)
    elif ext in DOCLING_EXT:
        from .readers.docling_reader import read_docling

        doc = read_docling(path, lambda: engine or _paddle())
    else:
        raise ValueError(f"지원하지 않는 형식입니다: {ext or path}")
    if ext not in (".xlsx", ".numbers"):
        promote_boxed_titles(doc.blocks)
    if ext in (".docx", ".hwpx", ".pages"):
        promote_by_style(doc.blocks)
    if ext not in (".xlsx", ".numbers"):
        doc.blocks = promote_strong_markers(doc.blocks)
    # OCR 은 글자 크기를 줄 높이로 어림하므로 더 넉넉하게 비교한다.
    assign_levels(doc.blocks, 0.12 if doc.parser == "paddle" else 0.04)
    return doc


def chunk_file(path: str | Path, config: ChunkConfig | None = None, engine: LayoutEngine | None = None) -> list[Chunk]:
    return Chunker(config).chunk(parse(path, engine))
