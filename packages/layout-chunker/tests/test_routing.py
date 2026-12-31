import json

import pytest

from layout_chunker import ChunkConfig, Chunker
from layout_chunker.headings import assign_levels
from layout_chunker.quality import check_page, check_replacement
from layout_chunker.readers.paddle import PaddleEngine


def res(i, *items, score=0.98, width=1000, ocr=None):
    """PP-StructureV3 결과 한 쪽. items 는 (분류, 글)"""
    blocks = [{"block_label": lb, "block_content": t, "block_bbox": [100, 50 + k * 60, 900, 90 + k * 60]} for k, (lb, t) in enumerate(items)]
    lines = ocr if ocr is not None else [t for _, t in items]
    return {"page_index": i, "width": width, "height": 1400, "parsing_res_list": blocks, "overall_ocr_res": {
        "rec_texts": lines, "rec_scores": [score] * len(lines), "rec_boxes": [[100, 0, 100 + 20 * len(t), 20] for t in lines]}}


class FakeVL:
    server_url = None
    _pipeline = object()

    def __init__(self, result=None, reason=None):
        self.result, self.reason, self.calls = result, reason, 0

    def unavailable_reason(self):
        return self.reason

    def read_pages(self, source):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return [self.result]


def engine(pages, vl, mode="auto"):
    e = PaddleEngine(mode=mode)
    e.read_pages = lambda path: pages
    e.vl = vl
    return e


GOOD = res(0, ("paragraph_title", "제1장 총칙"), ("text", "이 규정은 여비의 기준을 정한다."))
BAD = res(1, ("text", "묘큼 읽엇다 그래서"), score=0.6)
LAST = res(2, ("paragraph_title", "제2조(적용 범위)"), ("text", "모든 임직원에게 적용한다."))
FIXED = {k: v for k, v in res(0, ("paragraph_title", "제1조(목적)"), ("text", "여비 지급의 목적을 정한다.")).items() if k != "overall_ocr_res"}


def pages():
    return json.loads(json.dumps([GOOD, BAD, LAST]))


def test_only_doubtful_page_is_reread_and_hierarchy_spans_pages():
    vl = FakeVL(FIXED)
    doc = engine(pages(), vl).parse("a.png")
    assert vl.calls == 1
    assert [p.engine for p in doc.pages] == ["pp-structurev3", "paddle-vl", "pp-structurev3"]
    assert "신뢰도" in doc.pages[1].reasons[0] and not any(p.needs_review for p in doc.pages)
    assign_levels(doc.blocks)
    assert [(b.level, b.text, b.page) for b in doc.blocks if b.kind == "heading"] == [(1, "제1장 총칙", 1), (2, "제1조(목적)", 2), (2, "제2조(적용 범위)", 3)]


@pytest.mark.parametrize("vl,mode,note", [
    (FakeVL(FIXED, "GPU 없음"), "auto", "GPU 없음"),
    (FakeVL(FIXED), "fast", "빠르게 모드"),
    (FakeVL(RuntimeError("연결 실패")), "auto", "연결 실패"),
    (FakeVL({**FIXED, "parsing_res_list": []}), "auto", "더 짧아"),
])
def test_keeps_fast_result_and_marks_page_when_vl_cannot_help(vl, mode, note):
    doc = engine(pages(), vl, mode).parse("a.png")
    p = doc.pages[1]
    assert p.engine == "pp-structurev3" and p.needs_review and note in p.note
    assert any("묘큼" in b.text for b in doc.blocks)
    assert "1쪽" in doc.warnings[0]
    assign_levels(doc.blocks)
    chunks = Chunker(ChunkConfig(100, merge_below=0), len).chunk(doc)
    assert [c.needs_review for c in chunks if "묘큼" in c.text] == [True]
    assert not any(c.needs_review for c in chunks if c.page_end == 3)


def test_accurate_mode_requires_vl():
    e = PaddleEngine(mode="accurate")
    e.vl.unavailable_reason = lambda: "GPU 없음"
    with pytest.raises(RuntimeError, match="GPU 없음"):
        e.parse("a.png")
    with pytest.raises(ValueError):
        PaddleEngine(mode="빠름")


def test_confident_but_wrong_page_is_caught_by_other_signals():
    dense = res(0, ("text", "짧다"), score=0.99)
    dense["overall_ocr_res"]["rec_boxes"] = [[100, 0, 900, 20]]  # 긴 줄에서 두 글자만 읽음
    assert "적음" in check_page(dense)[0][0]
    table = res(0, ("text", "가나다라마바사"), score=0.99)
    table["table_res_list"] = [{"cell_box_list": [[0, 0, 1, 1]], "pred_html": "<table><tr><td>1</td><td>2</td></tr></table>"}]
    assert "표 구조" in check_page(table)[0][0]
    assert check_page(GOOD)[0] == []


class FakePdf:
    def __init__(self, words):
        self.words = words

    def has_text(self, page):
        return True

    def words_in_pixels(self, page, w, h):
        return self.words


def test_digital_page_uses_pdf_text_instead_of_confidence():
    page = res(0, ("text", "본문"), ("image", ""), score=0.1)
    assert check_page(page, FakePdf([("본문본문본문", 200, 60)]))[0] == []
    assert "빠짐" in check_page(page, FakePdf([("본문", 200, 60), ("빠진글자", 200, 1000)]))[0][0]
    assert "그림" in check_page(page, FakePdf([("본문", 200, 60), ("그림속글자", 200, 130)]))[0][0]


def test_vl_table_numbers_are_checked_against_pdf_text():
    old = res(0, ("table", "<table><tr><td>117.57</td></tr></table>"))
    new = res(0, ("table", "<table><tr><td>117.51</td></tr></table>"))
    pdf = FakePdf([("117.57", 200, 60)])
    assert check_replacement(old, old, pdf) == (True, None)
    ok, problem = check_replacement(old, new, pdf)
    assert ok and "117.51" in problem


def test_wrongly_rotated_page_is_read_again_upright():
    from types import SimpleNamespace

    flipped = {**res(0, ("text", "거꾸로"), score=0.5), "doc_preprocessor_res": {"angle": 180}}
    calls = []

    def predict(source, **kw):
        calls.append(kw)
        return [SimpleNamespace(json={"res": res(None, ("text", "바로 선 글이다"), score=0.97)})]

    e = engine([flipped], FakeVL(FIXED))
    e._pipeline = SimpleNamespace(predict=predict)
    doc = e.parse("a.png")
    assert len(calls) == 1 and calls[0]["use_doc_orientation_classify"] is False
    assert doc.blocks[0].text == "바로 선 글이다" and doc.pages[0].reasons == []


class _Words:
    """PDF 글자를 흉내 낸다: (낱말, x, y)"""

    def __init__(self, words):
        self.words = words

    def has_text(self, page):
        return True

    def words_in_pixels(self, page, w, h):
        return self.words

    def word_boxes(self, page, w, h):
        return [(t, x - 5, y - 5, x + 5, y + 5) for t, x, y in self.words]

    def cell_text(self, page, c, w, h):
        return " ".join(t for t, x, y in self.words if c[0] <= x <= c[2] and c[1] <= y <= c[3])

    def text(self, *a):
        return ""


def _table_page(cells):
    html = "<table><tr><td>항목</td><td>값</td></tr><tr><td>한도</td><td>주차장은 제외 상품권도 제외</td></tr></table>"
    return {"page_index": 0, "width": 400, "height": 400, "parsing_res_list": [{"block_label": "table", "block_bbox": [0, 0, 200, 200], "block_content": html}],
            "table_res_list": [{"cell_box_list": cells, "pred_html": html}]}


def test_table_keeps_ocr_when_cells_do_not_cover_the_table():
    from layout_chunker.readers.paddle import from_paddle

    words = _Words([("항목", 50, 25), ("값", 150, 25), ("한도", 50, 75), ("주차장은", 150, 75), ("제외", 180, 75), ("상품권도", 150, 150), ("제외", 180, 150),
                    ("별지", 150, 170), ("참조", 180, 170)])
    short = _table_page([[0, 0, 100, 50], [100, 0, 200, 50], [0, 50, 100, 100], [100, 50, 200, 100]])
    table = from_paddle([short], "", words).blocks[0]
    assert table.rows[1] == ["한도", "주차장은 제외 상품권도 제외"]
    assert any("칸에 맞지 않음" in r for r in check_page(short, words)[0])
    full = _table_page([[0, 0, 100, 50], [100, 0, 200, 50], [0, 50, 100, 200], [100, 50, 200, 200]])
    assert from_paddle([full], "", words).blocks[0].rows[1][1] == "주차장은 제외 상품권도 제외 별지 참조"
    assert not check_page(full, words)[0]


def test_scan_flags_text_missing_from_result():
    def page(content, label="text", box=(300, 0, 400, 20)):
        return {"page_index": 0, "width": 1000, "height": 100,
                "parsing_res_list": [{"block_label": label, "block_bbox": list(box), "block_content": content}],
                "overall_ocr_res": {"rec_texts": ["The", "quick", "brown", "fox"], "rec_scores": [0.99] * 4,
                                    "rec_boxes": [[i * 300, 0, i * 300 + 60, 20] for i in range(4)]}}

    assert any("결과에서 빠짐" in r for r in check_page(page("quick"))[0])
    assert not check_page(page("The quick\nbrown fox"))[0]
    assert not any("결과에서 빠짐" in r for r in check_page(page("", "image", (0, 0, 1000, 100)))[0])


def test_mixed_numbers_are_fixed_or_flagged():
    from layout_chunker.readers.paddle import from_paddle, mixed_rows

    def page(rows, kept):
        html = "<table>" + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>"
        ws = _Words([(t, 50 + 100 * c, 20 + 30 * r) for r, row in enumerate(kept) for c, t in enumerate(row) if t])
        return {"page_index": 0, "width": 500, "height": 300, "table_res_list": [],
                "parsing_res_list": [{"block_label": "table", "block_bbox": [0, 0, 500, 300], "block_content": html}]}, ws

    truth = [["나라", "수출", "증감", "비중"], ["일본", "1538.1", "2.4", "15.1"], ["중국", "2028.1", "-5.0", "19.9"], ["미국", "1938.5", "7.7", "18.8"]]
    mixed = [truth[0], ["일본", "1538.1 2028.1", "2.4", "19.9"], ["중국", "", "-5.0", "15.1"], truth[3]]
    res_, ws = page(mixed, truth)
    assert from_paddle([res_], "", ws).blocks[0].rows == truth
    assert mixed_rows(res_, ws) == (3, 0, True)
    # 숫자 줄이 하나뿐이면 열을 알 수 없으므로 고치지 않고 알린다.
    res_, ws = page([["합계 1.5", "2.5"], ["3.5", "4.5"]], [["합계", "1.5", "2.5", "3.5", "4.5"]])
    assert mixed_rows(res_, ws) == (1, 1, False)


def test_sentence_reporting_figures_is_not_a_heading():
    from layout_chunker.readers.paddle import _reports_values

    assert _reports_values("3 ’26년 11월 대구의 제조업 업황 BSI*는 68p (전월대비 보합) 비제조업 업황 BSI는 80p (전월대비 3p 상승)")
    assert _reports_values("□ 생활물가지수*는 전월대비 0.2%, 전년동월대비 2.8% 각각 상승")
    assert not _reports_values("2. 소비자물가지수 부문별 동향")
    assert not _reports_values("제3장 2026년 요금 인상")
