"""Google Document AI Layout Parser (선택 엔진). 호출할 때마다 요금이 든다.

문서 원본이 location 리전의 Google 서버로 전송된다. 그래서 이 엔진은 직접 만들어 넘길 때만
쓰이고, 다른 엔진이 실패해도 자동으로 대신 쓰이지 않으며, location 에는 기본값이 없다.
"""
from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

from ..model import Block, Document, build_grid

ONLINE_PAGE_LIMIT = 15  # 온라인 처리에서 PDF 한 번에 보낼 수 있는 쪽수
_MIME = {
    ".pdf": "application/pdf",
    ".html": "text/html",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _block_text(blocks) -> str:
    out = []
    for b in blocks:
        if b.text_block.text:
            out.append(b.text_block.text)
        out.append(_block_text(b.text_block.blocks))
        for e in b.list_block.list_entries:
            out.append(_block_text(e.blocks))
        for row in [*b.table_block.header_rows, *b.table_block.body_rows]:
            out.append(" ".join(_block_text(c.blocks) for c in row.cells))
    return "\n".join(t for t in out if t)


def from_layout(blocks, page_offset: int = 0) -> list[Block]:
    out: list[Block] = []
    for b in blocks:
        span = b.page_span
        page = span.page_start + page_offset if span.page_start else None
        end = span.page_end + page_offset if span.page_end else page
        if b.table_block.header_rows or b.table_block.body_rows:
            table = b.table_block
            if table.caption:
                out.append(Block("caption", table.caption, page=page, page_end=end))
            n_head = len(table.header_rows)
            cells, taken = [], set()
            for r, row in enumerate([*table.header_rows, *table.body_rows]):
                c = 0
                for cell in row.cells:
                    while (r, c) in taken:
                        c += 1
                    rs, cs = max(1, cell.row_span), max(1, cell.col_span)
                    taken.update((rr, cc) for rr in range(r, r + rs) for cc in range(c, c + cs))
                    cells.append((r, c, rs, cs, _block_text(cell.blocks)))
                    c += cs
            out.append(Block("table", rows=build_grid(cells, n_head or 1), header_rows=n_head or 1, page=page, page_end=end))
        elif b.list_block.list_entries:
            for e in b.list_block.list_entries:
                if text := _block_text(e.blocks):
                    out.append(Block("list_item", text, page=page, page_end=end))
        else:
            kind = b.text_block.type_
            text = b.text_block.text
            if text and kind not in ("header", "footer"):
                m = re.fullmatch(r"heading-(\d+)", kind)
                if kind == "title":
                    out.append(Block("title", text, level=0, page=page, page_end=end))
                elif m or kind == "subtitle":
                    out.append(Block("heading", text, level=int(m.group(1)) if m else 1, page=page, page_end=end))
                else:
                    out.append(Block("text", text, page=page, page_end=end))
            out.extend(from_layout(b.text_block.blocks, page_offset))
    return out


class DocumentAIEngine:
    def __init__(self, project: str, location: str, processor_id: str, version: str | None = None, client: Any = None):
        if not location:
            raise ValueError("location 을 지정해야 합니다. 문서가 이 리전으로 전송됩니다")
        self.project, self.location, self.processor_id, self.version = project, location, processor_id, version
        self._client = client

    @property
    def client(self):
        if self._client is None:
            from google.api_core.client_options import ClientOptions
            from google.cloud import documentai

            self._client = documentai.DocumentProcessorServiceClient(
                client_options=ClientOptions(api_endpoint=f"{self.location}-documentai.googleapis.com")
            )
        return self._client

    def _process(self, data: bytes, mime: str):
        from google.cloud import documentai

        name = f"projects/{self.project}/locations/{self.location}/processors/{self.processor_id}"
        if self.version:
            name += f"/processorVersions/{self.version}"
        request = documentai.ProcessRequest(
            name=name, raw_document=documentai.RawDocument(content=data, mime_type=mime)
        )
        return self.client.process_document(request=request).document.document_layout.blocks

    def parse(self, path: str | Path) -> Document:
        path = Path(path)
        ext = path.suffix.lower()
        if ext in (".jpg", ".jpeg", ".png"):  # 이미지는 직접 받지 않으므로 PDF 로 감싼다
            from PIL import Image

            buf = io.BytesIO()
            Image.open(path).convert("RGB").save(buf, "PDF", resolution=150)
            blocks = from_layout(self._process(buf.getvalue(), _MIME[".pdf"]))
        elif ext == ".pdf":
            import pypdfium2 as pdfium

            blocks = []
            src = pdfium.PdfDocument(str(path))
            try:
                for start in range(0, len(src), ONLINE_PAGE_LIMIT):
                    part = pdfium.PdfDocument.new()
                    part.import_pages(src, list(range(start, min(start + ONLINE_PAGE_LIMIT, len(src)))))
                    buf = io.BytesIO()
                    part.save(buf)
                    part.close()
                    blocks.extend(from_layout(self._process(buf.getvalue(), _MIME[".pdf"]), start))
            finally:
                src.close()
        elif ext in _MIME:
            blocks = from_layout(self._process(path.read_bytes(), _MIME[ext]))
        else:
            raise ValueError(f"Document AI 가 받지 않는 형식입니다: {ext}")
        return Document(blocks, str(path), "documentai")
