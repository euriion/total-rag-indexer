"""PaddleOCR-VL. 느리지만 정확한 비전 모델로, 사실상 GPU 가 필요하다.

server_url 을 주면 쪽 이미지를 그 서버로 보낸다. 직접 운영하는 서버(vLLM 등)만 지정해야 한다.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ..model import Document, PageInfo


def flag(value: Any) -> bool:
    return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")


def has_gpu() -> bool:
    try:
        import paddle

        return paddle.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0
    except Exception:  # paddle 이 없거나 드라이버가 맞지 않으면 GPU 가 없는 것으로 본다
        return False


class PaddleVLEngine:
    def __init__(self, version: str = "v1.8", server_url: str | None = None, backend: str = "vllm-server",
                 allow_cpu: bool | str = False, device: str | None = None, **options: Any):
        self.version, self.server_url, self.backend = version, server_url, backend
        self.allow_cpu, self.device, self.options = flag(allow_cpu), device, options
        self._pipeline = None

    def unavailable_reason(self) -> str | None:
        """쓸 수 없으면 이유를, 쓸 수 있으면 None 을 돌려준다."""
        if self.server_url or self.allow_cpu or has_gpu():
            return None
        return "PaddleOCR-VL 을 돌릴 GPU 나 서버가 없음"

    @property
    def pipeline(self):
        if self._pipeline is None:
            if reason := self.unavailable_reason():
                raise RuntimeError(f"{reason}. server_url 을 지정하거나, 느려도 괜찮으면 allow_cpu=True 로 켜세요")
            from paddleocr import PaddleOCRVL

            opts = {"use_doc_orientation_classify": True, "use_doc_unwarping": False, **self.options}
            if self.server_url:
                opts.update(vl_rec_backend=self.backend, vl_rec_server_url=self.server_url)
            if self.device or not has_gpu():
                opts["device"] = self.device or "cpu"
            self._pipeline = PaddleOCRVL(pipeline_version=self.version, **opts)
        return self._pipeline

    def read_pages(self, source: Any) -> list[dict]:
        """파일 경로나 쪽 이미지(BGR 배열)를 읽어 PP-StructureV3 와 같은 모양의 쪽 목록을 돌려준다."""
        source = str(source) if isinstance(source, (str, Path)) else source
        return [r.json["res"] for r in self.pipeline.predict(source)]

    def parse(self, path: str | Path) -> Document:
        from .paddle import PdfText, apply_bookmarks, from_paddle

        pdf = PdfText(path) if Path(path).suffix.lower() == ".pdf" else None
        try:
            started = time.monotonic()
            doc = from_paddle(self.read_pages(path), str(path), pdf)
            if pdf:
                apply_bookmarks(doc.blocks, pdf.bookmarks())
            n = len(pdf.pdf) if pdf else 1
            average = round((time.monotonic() - started) / max(n, 1), 2)
            doc.pages = [PageInfo(i + 1, "paddle-vl", seconds=average) for i in range(n)]
            return doc
        finally:
            if pdf:
                pdf.close()
