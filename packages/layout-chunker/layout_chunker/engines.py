"""pdf 와 이미지를 읽는 엔진 등록부. 이름과 옵션만 바꾸면 다른 엔진으로 교체된다."""
from __future__ import annotations

from importlib import import_module
from pathlib import Path
from typing import Any, Protocol

from .model import Document


class LayoutEngine(Protocol):
    """parse 하나만 구현하면 된다. 쪽 전체를 읽는 비전 모델(PaddleOCR-VL 등)도 같은 방식으로 붙인다.

    제목은 Block("heading"), 문서 제목은 Block("title") 로 돌려준다. 단계를 모르면 level 을 None 으로
    두면 되고, 그때는 번호와 font_size 로 추론한다.
    """

    def parse(self, path: str | Path) -> Document: ...


ENGINES: dict[str, str] = {
    "paddle": "layout_chunker.readers.paddle:PaddleEngine",
    "paddle-vl": "layout_chunker.readers.paddle_vl:PaddleVLEngine",
    "documentai": "layout_chunker.readers.documentai:DocumentAIEngine",
}


def register_engine(name: str, target: str) -> None:
    """target 은 "패키지.모듈:클래스" 형식이다."""
    ENGINES[name] = target


def create_engine(name: str = "paddle", **options: Any) -> LayoutEngine:
    target = ENGINES.get(name, name)
    module, sep, cls = target.partition(":")
    if not sep:
        raise ValueError(f"모르는 엔진입니다: {name} (사용 가능: {', '.join(ENGINES)}, 또는 '모듈:클래스')")
    return getattr(import_module(module), cls)(**options)
