"""글이 없고 그림만 있는 pptx 슬라이드의 글자를 OCR 로 읽는다."""
from __future__ import annotations

import io
import re
import tempfile
from collections import Counter
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median
from typing import Any

from ..model import Block, Document, PageInfo

_FEW_LETTERS = 30  # 그림 밖의 글이 이보다 적으면 그림이 본문인 슬라이드로 본다
_MIN_AREA = 0.15  # 슬라이드에서 이보다 작은 그림은 로고나 장식으로 본다


def _letters(text: str) -> int:
    return len(re.sub(r"[\W\d_]", "", text))


def _walk(shapes):
    for s in shapes:
        if hasattr(s, "shapes"):
            yield from _walk(s.shapes)
        else:
            yield s


def _crop(picture) -> bytes:
    """화면에 보이는 부분만 잘라 png 로 만든다."""
    from PIL import Image

    im = Image.open(io.BytesIO(picture.image.blob))
    w, h = im.size
    left, top, right, bottom = (max(0.0, v or 0.0) for v in (picture.crop_left, picture.crop_top, picture.crop_right, picture.crop_bottom))
    im = im.convert("RGBA").crop((round(w * left), round(h * top), max(round(w * (1 - right)), 1), max(round(h * (1 - bottom)), 1)))
    page = Image.new("RGB", im.size, "white")  # 투명한 바탕은 흰색으로 둔다
    page.paste(im, mask=im.getchannel("A"))
    out = io.BytesIO()
    page.save(out, "PNG")
    return out.getvalue()


def picture_slides(path: str | Path) -> tuple[dict[int, list[Any]], int, int]:
    """({슬라이드 번호: 읽을 그림 목록}, 전체 슬라이드 수, 슬라이드 폭). 숨긴 슬라이드도 다른 슬라이드처럼 읽는다."""
    from pptx import Presentation

    deck = Presentation(str(path))
    area = deck.slide_width * deck.slide_height
    found: dict[int, list[Any]] = {}
    for n, slide in enumerate(deck.slides, 1):
        shapes = list(_walk(slide.shapes))
        if any(getattr(s, "has_table", False) or getattr(s, "has_chart", False) for s in shapes):
            continue
        if sum(_letters(s.text_frame.text) for s in shapes if s.has_text_frame) >= _FEW_LETTERS:
            continue
        pictures = [s for s in shapes if hasattr(s, "crop_left") and (s.width or 0) * (s.height or 0) >= area * _MIN_AREA]
        if pictures:
            found[n] = sorted(pictures, key=lambda s: (s.top or 0, s.left or 0))
    return found, len(deck.slides), deck.slide_width


def read_picture_slides(doc: Document, path: str | Path, engine: Callable[[], Any]) -> int:
    """그림뿐인 슬라이드의 글을 doc 의 제자리에 넣고, 읽은 그림의 수를 돌려준다."""
    slides, total, deck_width = picture_slides(path)
    if not slides:
        return 0
    try:
        reader = engine()
    except ImportError as e:
        doc.warnings.append(f"그림으로만 된 슬라이드 {len(slides)}장은 OCR 이 설치되어 있지 않아 읽지 않았습니다: {e}")
        return 0
    parse = getattr(reader, "parse_picture", reader.parse)
    read: dict[int, list[Block]] = {}
    infos: dict[int, PageInfo] = {}
    failed: list[int] = []
    done = 0
    with tempfile.TemporaryDirectory() as tmp:
        for n, pictures in slides.items():
            for k, picture in enumerate(pictures):
                file = Path(tmp) / f"slide-{n}-{k}.png"
                try:
                    file.write_bytes(_crop(picture))
                except Exception:  # wmf, emf 처럼 열 수 없는 그림이거나 연결만 된 그림
                    failed.append(n)
                    continue
                got = parse(file)
                done += 1
                scale = 1000 / _png_width(file) * picture.width / deck_width
                for b in got.blocks:
                    b.page = b.page_end = n
                    b.font_size = b.font_size and b.font_size * scale  # 그림마다 해상도가 달라 슬라이드 폭을 기준으로 맞춘다
                read.setdefault(n, []).extend(got.blocks)
                for info in got.pages:
                    old = infos.get(n)
                    infos[n] = info if old is None else PageInfo(
                        n, info.engine, old.reasons + info.reasons, old.needs_review or info.needs_review,
                        "; ".join(filter(None, dict.fromkeys((old.note, info.note)))), old.seconds + info.seconds, info.signals)
                    infos[n].page = n
    _drop_repeats(read)
    _settle_titles(read)
    for n, blocks in read.items():
        at = next((i for i, b in enumerate(doc.blocks) if b.page and b.page > n), len(doc.blocks))
        doc.blocks[at:at] = blocks
    if infos:
        doc.pages = [infos.get(n) or PageInfo(n, doc.parser) for n in range(1, total + 1)]
        if review := sum(p.needs_review for p in doc.pages):
            doc.warnings.append(f"그림으로 된 슬라이드 {len(read)}장 중 {review}장은 인식 결과를 확인해야 합니다")
    if failed:
        doc.warnings.append(f"그림을 열 수 없어 읽지 못한 슬라이드: {', '.join(map(str, dict.fromkeys(failed)))}")
    return done


def _png_width(file: Path) -> int:
    return int.from_bytes(file.read_bytes()[16:20], "big")


def _drop_repeats(read: dict[int, list[Block]]) -> None:
    """슬라이드마다 되풀이되는 회사 이름, 꼬리말을 뺀다. 로고의 영문은 조금씩 다르게 읽히므로 비슷하면 같다고 본다."""
    def key(b: Block) -> str:
        return re.sub(r"[\W\d_]+", "", b.text).lower()

    small = {n: {key(b) for b in blocks if b.kind == "text" and len(b.text) <= 40} - {""} for n, blocks in read.items()}

    def repeated(k: str) -> bool:
        if re.search(r"[가-힣]", k):
            return (same := sum(k in ks for ks in small.values())) >= 3 and same * 2 > len(read)
        return len(k) >= 5 and sum(any(SequenceMatcher(None, k, o).ratio() >= 0.75 for o in ks) for ks in small.values()) >= 4

    gone = {k for ks in small.values() for k in ks if repeated(k)}
    for n, blocks in read.items():
        read[n] = [b for b in blocks if not (b.kind == "text" and len(b.text) <= 40 and key(b) in gone)]


def _settle_titles(read: dict[int, list[Block]]) -> None:
    """슬라이드 제목은 하나로 두고, 화면 캡처 속의 큰 글이나 작은 글이 제목 행세를 하지 않게 한다."""
    tops: dict[int, Block] = {}
    for n, blocks in read.items():
        if top := next((b for b in blocks if b.kind in ("title", "heading")), None):
            tops[n] = top
    usual = median(b.font_size or 0 for b in tops.values()) if tops else 0
    for n, top in tops.items():
        if top.kind == "title" and len(tops) > 2 and (top.font_size or 0) < usual * 1.25:
            top.kind, top.level = "heading", None  # 다른 슬라이드의 제목과 크기가 같으면 장 제목이 아니다
        for b in read[n]:
            if b is top or b.kind not in ("title", "heading") or not b.font_size or not top.font_size:
                continue
            b.kind, b.level = ("heading" if top.font_size * 0.5 <= b.font_size <= top.font_size * 1.05 else "text"), None
