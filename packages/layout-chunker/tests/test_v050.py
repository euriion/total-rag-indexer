import io

import pytest

from layout_chunker.headings import assign_levels, promote_by_style
from layout_chunker.model import Block, Document, split_banners
from layout_chunker.readers.paddle import from_paddle


def res(*items, page=0):
    blocks = [{"block_label": k, "block_content": t, "block_bbox": [0, 10 * i, 100, 10 * i + 9]} for i, (k, t) in enumerate(items)]
    return {"page_index": page, "width": 800, "height": 1000, "parsing_res_list": blocks}


def test_section_titles_buried_in_scanned_text():
    d = from_paddle([
        res(("paragraph_title", "강원도고시제1,457호"), ("paragraph_title", "3.江陵警察署管轄地域"), ("text", "①江陵支院\n\n1.金順學家")),
        res(("text", "周圍地域안\n\n4.三陟警察署管轄地域\n①三陟驛\n\n5.寧越警察署管轄地域\n①雙龍驛"), ("paragraph_title", "강원도고시제1,458호"), ("text", "본문"), page=1),
    ])
    assign_levels(d.blocks)
    assert [(b.level, b.text) for b in d.blocks if b.kind == "heading"] == [
        (1, "강원도고시제1,457호"), (2, "3.江陵警察署管轄地域"), (2, "4.三陟警察署管轄地域"), (2, "5.寧越警察署管轄地域"), (1, "강원도고시제1,458호")]
    assert any("1.金順學家" in b.text for b in d.blocks if b.kind == "text")


def test_strategy_titles_and_arrow_lines():
    body = Block("text", "본문 문단입니다. " * 20, font_size=15)
    blocks = [Block("heading", "Ⅳ. 전략별 추진과제", font_size=17), body,
              Block("text", "(전략4) 통합돌봄 제도 운영 기반 고도화", font_size=16),
              Block("text", "⇨ (목표) 순차적으로 서비스 연계 추진", font_size=15, bold=True)]
    promote_by_style(blocks)
    assert [b.kind for b in blocks] == ["heading", "text", "heading", "text"]


def test_unit_line_is_not_the_table_header():
    cells = [(0, 0, 1, 1, ""), (0, 1, 1, 1, ""), (0, 2, 1, 1, "(단위 : 건, 억원)"),
             (1, 0, 1, 1, "시도명"), (1, 1, 1, 1, "건수"), (1, 2, 1, 1, "금액"), (2, 0, 1, 1, "경기도"), (2, 1, 1, 1, "1"), (2, 2, 1, 1, "2")]
    banners, rest = split_banners(cells)
    assert banners == ["(단위 : 건, 억원)"]
    assert [c[4] for c in rest if c[0] == 0] == ["시도명", "건수", "금액"]


class FakeEngine:
    def __init__(self):
        self.calls = 0

    def parse(self, path):
        self.calls += 1
        return Document([Block("heading", f"그림 제목 {self.calls}", font_size=30.0), Block("text", "그림 속의 본문")], str(path), "fake")


def deck(path, *slides):
    pptx = pytest.importorskip("pptx")
    from PIL import Image

    raw = io.BytesIO()
    Image.new("RGB", (640, 360), "white").save(raw, "PNG")
    p = pptx.Presentation()
    for kind in slides:
        s = p.slides.add_slide(p.slide_layouts[6])
        if kind in ("text", "both"):
            s.shapes.add_textbox(0, 0, p.slide_width, 900000).text_frame.text = "글상자에 적은 본문은 그대로 읽는다. " * 3
        if kind in ("picture", "both"):
            s.shapes.add_picture(io.BytesIO(raw.getvalue()), 0, 0, p.slide_width, p.slide_height)
        if kind == "logo":
            s.shapes.add_picture(io.BytesIO(raw.getvalue()), 0, 0, p.slide_width // 10, p.slide_height // 10)
    p.save(path)
    return path


def test_picture_only_slides_are_read_in_place(tmp_path):
    pytest.importorskip("docling")
    from layout_chunker import parse

    engine = FakeEngine()
    d = parse(deck(tmp_path / "a.pptx", "text", "picture", "both", "logo", "picture"), engine)
    assert engine.calls == 2
    assert [b.page for b in d.blocks if "그림 제목" in b.text] == [2, 5]
    pages = [b.page for b in d.blocks]
    assert pages == sorted(pages)
    assert d.warnings == ["그림 2개 안의 글자는 읽지 않았습니다"]


def test_ocr_engine_is_not_built_without_picture_slides(tmp_path):
    pytest.importorskip("docling")
    from layout_chunker.readers.docling_reader import read_docling

    def boom():
        raise AssertionError("엔진을 만들면 안 된다")

    read_docling(deck(tmp_path / "b.pptx", "text", "both"), boom)


def test_missing_ocr_is_reported(tmp_path):
    pytest.importorskip("docling")
    from layout_chunker.readers.docling_reader import read_docling

    def missing():
        raise ImportError("paddleocr")

    d = read_docling(deck(tmp_path / "c.pptx", "picture"), missing)
    assert any("OCR 이 설치되어 있지 않아" in w for w in d.warnings)


def test_text_in_side_by_side_boxes_is_not_interleaved():
    from layout_chunker.readers.paddle import _keep_picture_text

    r = res(("image", ""))
    r["parsing_res_list"][0]["block_bbox"] = [0, 0, 800, 400]
    lines = [("둘째 상자 첫 줄", [400, 11, 600, 31], 0.99), ("첫째 상자 첫 줄", [0, 12, 200, 32], 0.99), ("첫째 상자 둘째 줄", [0, 36, 200, 56], 0.99),
             ("둘째 상자 둘째 줄", [400, 36, 600, 56], 0.99), ("흐린 글씨", [0, 200, 200, 220], 0.5)]
    r["overall_ocr_res"] = {"rec_texts": [t for t, _, _ in lines], "rec_boxes": [b for _, b, _ in lines], "rec_scores": [s for _, _, s in lines]}
    assert _keep_picture_text(r) == 1
    assert [b["block_content"] for b in r["parsing_res_list"]] == ["첫째 상자 첫 줄\n첫째 상자 둘째 줄", "둘째 상자 첫 줄\n둘째 상자 둘째 줄"]


def test_headline_much_bigger_than_a_notice_number_starts_a_new_part():
    blocks = [Block("heading", "강원도고시제1,458호", font_size=19), Block("text", "본문"), Block("heading", "휘보", font_size=47)]
    assign_levels([Block("title", "관보", font_size=60), *blocks])
    assert blocks[2].level <= blocks[0].level
