import pytest

from layout_chunker import Block, ChunkConfig, Chunker, Document
from layout_chunker.headings import assign_levels, promote_by_style, promote_strong_markers

words = lambda s: len(s.split())  # 테스트용 토큰 = 어절


def H(text, level=None, size=None):
    return Block("heading", text, level=level, font_size=size)


def levels(blocks):
    assign_levels(blocks)
    return [b.level for b in blocks if b.kind in ("title", "heading")]


def test_korean_numbering_levels():
    names = ["제1장 총칙", "제1절 통칙", "제1조(목적)", "1. 가", "가. 나", "1) 다", "가) 라", "(1) 마", "(가) 바", "① 사", "제2장 보칙", "부칙"]
    assert levels([H(n) for n in names]) == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 1, 1]


def test_report_numbering_and_dotted():
    assert levels([H(n) for n in ["Ⅰ. 개요", "1. 배경", "1.1 현황", "1.2.1 세부", "2. 목적", "Ⅱ. 계획", "가. 일정"]]) == [1, 2, 3, 4, 2, 1, 2]


def test_plan_with_strategy_and_number_boxes():
    names = ["Ⅳ. 추진과제", "(전략1) 통합지원체계 구축", "1. [대상 확대] 단계적 확대", "1 확대 원칙", "➊ 재정립", "2 정비", "2. [판정] 최소화", "(전략2) 재편"]
    assert levels([H(n) for n in names]) == [1, 2, 3, 4, 5, 4, 3, 2]


def test_unnumbered_by_font_size():
    assert levels([H("2026 사업계획", size=30), H("1. 개요", size=20), H("배경 설명", size=20), H("1.1 상세", size=15), H("참고", size=15)]) == [0, 1, 1, 2, 2]
    assert levels([H("큰 제목", size=30), H("작은 제목", size=20), H("큰 제목 둘", size=29)]) == [1, 2, 1]


def test_explicit_levels_win_and_inferred_nest():
    assert levels([H("개요", 1), H("상세", 3), H("다음", 1)]) == [1, 2, 1]
    b = [H("제1장 총칙", 1), H("제1조(목적)"), H("제2장 보칙", 1)]
    assert levels(b) == [1, 2, 1]


def test_article_split_but_not_reference():
    out = promote_strong_markers([
        Block("text", "제1조(목적) 이 규정은 목적을 정한다."),
        Block("text", "제5조(휴가)에 따라 신청한다."),
        Block("text", "제1장 총칙 ........ 3"),
        Block("text", "제2장에서 정한 바에 따른다."),
    ])
    assert promote_strong_markers([Block("text", "第1章 總則")])[0].kind == "heading"
    assert [(b.kind, b.text) for b in out][:2] == [("heading", "제1조(목적)"), ("text", "이 규정은 목적을 정한다.")]
    assert all(b.kind == "text" for b in out[2:])


def test_style_promotion_skipped_when_mostly_bold():
    b = [Block("text", "모두 굵은 글", bold=True), Block("text", "본문도 굵다", bold=True)]
    promote_by_style(b)
    assert all(x.kind == "text" for x in b)


def doc():
    return Document([
        Block("title", "여비 규정", level=0, page=1),
        Block("heading", "제1장 총칙", level=1, page=1),
        Block("heading", "제1조(목적)", level=2, page=1),
        Block("text", " ".join(f"문장{i} 끝." for i in range(150)), page=1, page_end=2),
        Block("heading", "제2장 보칙", level=1, page=3),
        Block("heading", "제2조(빈 조)", level=2, page=3),
    ])


def test_every_chunk_has_ancestors_and_fits():
    chunks = Chunker(ChunkConfig(100, merge_below=0), words).chunk(doc())
    assert len(chunks) > 2
    for c in chunks[:-1]:
        assert c.headings == ["여비 규정", "제1장 총칙", "제1조(목적)"]
        assert c.text.startswith("# 여비 규정\n## 제1장 총칙\n### 제1조(목적)\n\n")
        assert (c.page_start, c.page_end) == (1, 2)
    assert all(c.token_count <= 100 for c in chunks)
    assert chunks[-1].headings == ["여비 규정", "제2장 보칙"] and "제2조(빈 조)" in chunks[-1].text


@pytest.mark.parametrize("anc", [True, False])
@pytest.mark.parametrize("merge", [0, 100])
def test_no_content_lost(anc, merge):
    chunks = Chunker(ChunkConfig(100, anc, merge), words).chunk(doc())
    body = "\n".join(c.content for c in chunks)
    for i in range(150):
        assert body.count(f"문장{i} ") == 1
    text = "\n".join(c.text for c in chunks)
    for h in ("여비 규정", "제1장 총칙", "제1조(목적)", "제2장 보칙", "제2조(빈 조)"):
        assert h in text
        if not anc:
            assert text.count(h) == 1


def test_table_repeats_header_and_keeps_rows():
    rows = [["직급", "한도"]] + [[f"직급{i}", f"{i}원"] for i in range(80)]
    chunks = Chunker(ChunkConfig(100), words).chunk(Document([Block("table", rows=rows)]))
    assert len(chunks) > 3
    assert all(c.content.startswith("| 직급 | 한도 |\n| --- | --- |\n") for c in chunks)
    assert all(c.token_count <= 100 for c in chunks)
    assert sum(c.content.count("원 |") for c in chunks) == 80


def test_huge_table_row_and_unbroken_text_fit():
    chars = len
    rows = [["항목", "설명"], ["가", "나" * 900], ["다", "라"]]
    chunks = Chunker(ChunkConfig(100), chars).chunk(Document([Block("table", rows=rows), Block("text", "마" * 350)]))
    assert all(c.token_count <= 100 for c in chunks)
    joined = "".join(c.content for c in chunks)
    assert joined.count("나") == 900 and joined.count("마") == 350 and "| 다 | 라 |" in joined


def test_long_ancestor_path_keeps_nearest():
    b = [Block("heading", f"단계{i} " + "긴 제목 " * 10, level=i) for i in range(1, 6)] + [Block("text", "본문 하나.")]
    c = Chunker(ChunkConfig(100), words).chunk(Document(b))[0]
    assert c.token_count <= 100 and "단계5" in c.text and "본문 하나." in c.text and len(c.headings) == 5


def test_small_siblings_merge_only_inside_parent():
    b = [H("제1장 가", 1), H("제1조(ㄱ)", 2), Block("text", "본문 일."), H("제2조(ㄴ)", 2), Block("text", "본문 이."),
         H("제2장 나", 1), H("제3조(ㄷ)", 2), Block("text", "본문 삼.")]
    chunks = Chunker(ChunkConfig(100), words).chunk(Document(b))
    assert len(chunks) == 2
    assert chunks[0].headings == ["제1장 가"] and "## 제1조(ㄱ)".strip("#") in chunks[0].content and "본문 이." in chunks[0].content
    assert "제3조" not in chunks[0].text


@pytest.mark.parametrize("size", [99, 501])
def test_size_range(size):
    with pytest.raises(ValueError):
        ChunkConfig(size)
