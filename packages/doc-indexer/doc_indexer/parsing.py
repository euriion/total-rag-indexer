"""변환기(total_rag_indexer)와 청커(layout_chunker)를 부르는 유일한 곳."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Any

from .config import ConfigError, ParserConfig, load_target
from .model import PermanentError

LEGACY_EXT = {".doc", ".ppt", ".xls", ".hwp"}
CONVERTIBLE_EXT = LEGACY_EXT | {".docx", ".pptx", ".xlsx", ".hwpx"}
PAGED_EXT = {".pdf", ".jpg", ".jpeg", ".png"}
# 그림뿐인 슬라이드도 설정한 엔진으로 읽는다. 넘기지 않으면 청커가 기본 PaddlePaddle 을 따로 띄운다.
OCR_EXT = PAGED_EXT | {".pptx"}


@dataclass
class Parsed:
    chunks: list[Any]  # layout_chunker.Chunk
    parser: str
    converter: str | None = None
    page_count: int | None = None
    review_pages: int | None = None
    detail: Any = None
    warnings: list[str] = field(default_factory=list)
    seconds: dict[str, float] = field(default_factory=dict)


class DocumentParser:
    def __init__(self, config: ParserConfig):
        try:
            import layout_chunker
        except ModuleNotFoundError as e:
            raise ConfigError("layout_chunker 가 설치되어 있지 않습니다") from e
        self.lc = layout_chunker
        self.config = config
        self.chunker = layout_chunker.Chunker(layout_chunker.ChunkConfig(
            config.chunk_size, config.include_ancestor_headings, config.merge_below))
        self._engine: Any = None
        try:
            self.convert = load_target(config.converter)
        except ModuleNotFoundError as e:
            if e.name != config.converter.split(".")[0].split(":")[0]:
                raise
            self.convert = None  # 구형 문서만 처리하지 못한다

    @property
    def engine(self) -> Any:
        # 모델을 읽는 데 오래 걸리므로 PDF 나 이미지를 처음 만났을 때 만든다.
        if self._engine is None:
            self._engine = self.lc.create_engine(self.config.engine, **self.config.engine_options)
        return self._engine

    def parse(self, path: Path, workdir: Path) -> Parsed:
        seconds: dict[str, float] = {}
        warnings: list[str] = []
        converter = None
        ext = path.suffix.lower()
        if ext in CONVERTIBLE_EXT and self.convert is not None:
            t = perf_counter()
            out = workdir / "converted"
            out.mkdir()
            r = self.convert(str(path), str(out))
            if r.status not in ("converted", "passthrough"):
                raise PermanentError(f"문서 변환 실패: {getattr(r, 'error', None) or r.status}")
            if r.status == "converted":
                converter = str(getattr(r, "engine", None) or "total_rag_indexer")
                seconds["convert"] = perf_counter() - t
            warnings += [str(w) for w in getattr(r, "warnings", None) or []]
            path = Path(r.output)
        elif ext in LEGACY_EXT:
            raise PermanentError(f"{ext} 변환기가 설치되어 있지 않습니다 ({self.config.converter})")

        t = perf_counter()
        doc = self.lc.parse(path, self.engine if path.suffix.lower() in OCR_EXT else None)
        seconds["parse"] = perf_counter() - t
        t = perf_counter()
        chunks = self.chunker.chunk(doc)
        seconds["chunk"] = perf_counter() - t
        warnings += [str(w) for w in doc.warnings]
        # pdf 와 이미지에는 쪽마다 어떤 엔진이 왜 읽었는지의 기록이 있다. 다른 형식에는 없다.
        infos = [asdict(p) for p in doc.pages]
        parser = doc.parser or "unknown"
        if infos:
            parser = " + ".join(f"{e} {n}쪽" for e, n in Counter(p["engine"] for p in infos).most_common())
        pages = [p for b in doc.blocks for p in (b.page, b.page_end) if p]
        return Parsed(
            chunks, parser, converter,
            page_count=len(infos) or max(pages, default=None),
            review_pages=sum(p["needs_review"] for p in infos) if infos else None,
            detail=infos or None,
            warnings=warnings, seconds=seconds)
