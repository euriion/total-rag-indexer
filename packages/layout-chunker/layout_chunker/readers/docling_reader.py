"""Docling 으로 docx, pptx, xlsx, html, md, Pages, Numbers, Keynote 를 읽는다."""
from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from lxml import etree

from ..headings import looks_like_heading
from ..model import Block, Document, build_grid, grow_header, split_banners
from .docx_revisions import accept_revisions
from .slides import read_picture_slides

_SKIP = {"page_header", "page_footer", "document_index", "picture", "chart", "empty_value"}
_KIND = {"code": "code", "formula": "formula", "caption": "caption", "footnote": "footnote", "list_item": "list_item"}


@lru_cache(maxsize=1)
def _converter():
    from docling.document_converter import DocumentConverter

    return DocumentConverter()


def from_docling(d, source: str = "", *, trust_levels: bool = True) -> Document:
    """DoclingDocument 를 공통 구조로 옮긴다.

    PDF 에서 온 제목은 Docling 이 모두 1단계로 두므로 trust_levels=False 로 불러 다시 추론한다.
    """
    blocks: list[Block] = []
    skipped_pictures = 0
    for item, _ in d.iterate_items(with_groups=True):
        label = getattr(item.label, "value", str(item.label))
        prov = getattr(item, "prov", None) or []
        page = prov[0].page_no if prov else None
        page_end = prov[-1].page_no if prov else None
        if label == "sheet":  # 엑셀 시트 이름을 제목으로 쓴다
            blocks.append(Block("title", item.name, level=0))
            continue
        if label in ("picture", "chart"):
            skipped_pictures += 1
        if label in _SKIP:
            continue
        if hasattr(item, "data") and hasattr(item.data, "table_cells"):
            cells = item.data.table_cells
            head = {c.start_row_offset_idx for c in cells if c.column_header}
            n_head = 0
            while n_head in head:
                n_head += 1
            n_head = n_head or 1
            banners, spans = split_banners(
                [(c.start_row_offset_idx, c.start_col_offset_idx, c.row_span, c.col_span, c.text) for c in cells]
            )
            blocks.extend(Block("caption", t, page=page, page_end=page_end) for t in banners)
            n_head = grow_header(spans, max(n_head - len(banners), 1))
            rows = build_grid(spans, n_head)
            blocks.append(Block("table", rows=rows, header_rows=n_head, page=page, page_end=page_end))
            continue
        text = getattr(item, "text", "") or ""
        if not text.strip():
            continue
        bold = bool(getattr(getattr(item, "formatting", None), "bold", False))
        block = Block("text", text, page=page, page_end=page_end, bold=bold)
        if label == "title":
            block.kind, block.level = "title", 0
        elif label == "section_header" and looks_like_heading(text, 200):
            block.kind, block.level = "heading", item.level if trust_levels else None
            if not trust_levels and prov:
                block.font_size = abs(prov[0].bbox.t - prov[0].bbox.b)
        else:
            block.kind = _KIND.get(label, "text")
            if block.kind == "list_item" and getattr(item, "enumerated", False) and item.marker:
                block.text = f"{item.marker} {text}"
        blocks.append(block)
    doc = Document(blocks, source, "docling")
    if skipped_pictures:
        doc.warnings.append(_unread(skipped_pictures))
    return doc


def _unread(n: int) -> str:
    return f"그림 {n}개 안의 글자는 읽지 않았습니다"


def _hidden_sheets(path: str | Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        book = etree.fromstring(z.read("xl/workbook.xml"), etree.XMLParser(resolve_entities=False, no_network=True))
    return [e.get("name", "") for e in book.iter("{*}sheet") if e.get("state") in ("hidden", "veryHidden")]


def read_docling(path: str | Path, engine: Callable[[], Any] | None = None) -> Document:
    """engine 은 OCR 엔진을 만드는 함수다. 그림뿐인 슬라이드가 있을 때만 부른다."""
    doc = _read(path)
    if Path(path).suffix.lower() == ".pptx" and engine:
        skipped = [w for w in doc.warnings if w.endswith("안의 글자는 읽지 않았습니다")]
        if skipped and (done := read_picture_slides(doc, path, engine)):
            left = int(re.search(r"\d+", skipped[0]).group()) - done
            doc.warnings = [w for w in doc.warnings if w not in skipped] + ([_unread(left)] if left > 0 else [])
    if Path(path).suffix.lower() == ".xlsx" and (hidden := _hidden_sheets(path)):
        doc.warnings.append(f"숨긴 시트 {len(hidden)}개는 읽지 않았습니다: {', '.join(hidden)[:200]}")
    return doc


def _read(path: str | Path) -> Document:
    accepted = None
    if Path(path).suffix.lower() == ".docx" and zipfile.is_zipfile(path):
        accepted = accept_revisions(path)
    if accepted is None:
        return from_docling(_converter().convert(str(path)).document, str(path))
    from docling.datamodel.base_models import DocumentStream

    data, removed = accepted
    stream = DocumentStream(name=Path(path).name, stream=io.BytesIO(data))
    doc = from_docling(_converter().convert(stream).document, str(path))
    if removed:
        doc.warnings.append(f"변경 추적으로 삭제된 내용 {removed}곳을 뺐습니다")
    return doc
