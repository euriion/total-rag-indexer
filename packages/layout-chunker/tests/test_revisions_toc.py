"""변경 추적으로 지운 글과 목차 처리."""
import docx
import pytest
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from layout_chunker import Block, Chunker, Document, parse
from layout_chunker.headings import assign_levels, is_toc_title
from test_readers import hwpx, outline, p, tc

BEGIN, END = '<hp:deleteBegin Id="{0}" TcId="1"/>', '<hp:deleteEnd Id="{0}" TcId="1" paraend="0"/>'


def d(text, i=1):
    return BEGIN.format(i) + text + END.format(i)


def raw(*runs, para=0):
    return f'<hp:p paraPrIDRef="{para}">' + "".join(f'<hp:run charPrIDRef="0">{r}</hp:run>' for r in runs) + "</hp:p>"


def tbl(*cells):
    return "<hp:tbl><hp:tr>" + "".join(tc(0, i, c) for i, c in enumerate(cells)) + "</hp:tr></hp:tbl>"


def everything(doc):
    return "\n".join(b.text + str(b.rows or "") for b in doc.blocks) + "\n".join(c.text for c in Chunker(count_tokens=len).chunk(doc))


def read(tmp_path, body, header=""):
    hwpx(tmp_path / "a.hwpx", body)
    return parse(tmp_path / "a.hwpx")


def test_hwpx_deleted_text_inside_one_run(tmp_path):
    ins = '<hp:insertBegin Id="2" TcId="2"/>200만원<hp:insertEnd Id="2" TcId="2"/>'
    doc = read(tmp_path, p("한도는 " + d('비밀<hp:tab/>100<hp:lineBreak/>만원') + ins + "입니다"))
    assert [b.text for b in doc.blocks] == ["한도는 200만원입니다"]
    assert any("변경 추적" in w for w in doc.warnings)


def test_hwpx_deletion_across_runs_paragraphs_and_objects(tmp_path):
    note = "<hp:ctrl><hp:footNote><hp:subList>" + p("비밀각주") + "</hp:subList></hp:footNote></hp:ctrl>"
    rect = "<hp:rect><hp:drawText><hp:subList>" + p("비밀상자") + "</hp:subList></hp:drawText></hp:rect>"
    body = (
        raw("<hp:t>앞" + BEGIN.format(1) + "비밀1</hp:t>", "<hp:t>비밀2</hp:t>")
        + p("비밀 제목", 1)
        + raw(tbl("비밀표", "비밀값"), rect, note, "<hp:equation><hp:script>비밀식</hp:script></hp:equation>")
        + raw("<hp:t>비밀3" + END.format(1) + "뒤</hp:t>")
        + p("총칙", 1)
    )
    doc = read(tmp_path, body)
    assert "비밀" not in everything(doc)
    # 지운 개요 문단은 자동 번호도 차지하지 않는다
    assert [b.text for b in doc.blocks] == ["앞", "뒤", "제1장 총칙"]


def test_hwpx_deletion_inside_cell_does_not_leak_out(tmp_path):
    doc = read(tmp_path, raw(tbl("한도", "100" + d("비밀"))) + p("다음 문단"))
    assert doc.blocks[0].rows == [["한도", "100"]] and doc.blocks[1].text == "다음 문단"


@pytest.mark.parametrize("place", ["run", "ctrl"])
def test_hwpx_marks_outside_text_element(tmp_path, place):
    wrap = (lambda x: x) if place == "run" else (lambda x: f"<hp:ctrl>{x}</hp:ctrl>")
    doc = read(tmp_path, raw("<hp:t>앞</hp:t>", wrap(BEGIN.format(1)), "<hp:t>비밀</hp:t>", wrap(END.format(1)), "<hp:t>뒤</hp:t>"))
    assert [b.text for b in doc.blocks] == ["앞뒤"]


def test_hwpx_unpaired_begin_ends_with_its_paragraph(tmp_path):
    doc = read(tmp_path, p("앞" + BEGIN.format(7) + "비밀") + p("다음 문단"))
    assert [b.text for b in doc.blocks] == ["앞", "다음 문단"]


def test_docx_revisions(tmp_path):
    ns, a = nsdecls("w"), 'w:id="1" w:author="a" w:date="2026-01-01T00:00:00Z"'

    def r(t, kind="t"):
        return f'<w:r><w:{kind} xml:space="preserve">{t}</w:{kind}></w:r>'

    def cell(t, gone=False):
        return "<w:tc><w:p>" + (f'<w:del {a}>{r(t, "delText")}</w:del>' if gone else r(t)) + "</w:p></w:tc>"

    word = docx.Document()
    for x in [
        f'<w:p {ns}>{r("앞 ")}<w:del {a}>{r("비밀1", "delText")}</w:del><w:ins {a}>{r("새글")}</w:ins>{r(" 뒤")}</w:p>',
        f'<w:p {ns}><w:pPr><w:rPr><w:moveFrom {a}/></w:rPr></w:pPr><w:moveFrom {a}>{r("비밀2")}</w:moveFrom></w:p>',
        f'<w:p {ns}><w:moveTo {a}>{r("옮긴 글")}</w:moveTo></w:p>',
        f'<w:tbl {ns}><w:tblPr/><w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid><w:tr>{cell("항목")}{cell("값")}</w:tr>'
        f'<w:tr><w:trPr><w:del {a}/></w:trPr>{cell("비밀3", True)}{cell("비밀4", True)}</w:tr><w:tr>{cell("남음")}{cell("1")}</w:tr></w:tbl>',
    ]:
        word.element.body[-1].addprevious(parse_xml(x))
    word.save(tmp_path / "a.docx")
    doc = parse(tmp_path / "a.docx")
    assert "비밀" not in everything(doc)
    assert [b.text for b in doc.blocks if b.text] == ["앞 새글 뒤", "옮긴 글"]
    assert next(b.rows for b in doc.blocks if b.rows) == [["항목", "값"], ["남음", "1"]]
    assert doc.warnings


@pytest.mark.parametrize("title", ["목차", "목 차", "목   차", "< 목 차 >", "[목차]", "차 례", "표 목차", "CONTENTS", "Table of Contents", "目 次"])
def test_toc_titles(title):
    assert is_toc_title(title)


def test_not_toc_titles():
    assert not any(map(is_toc_title, ["목차 작성 방법", "항목 차이", "순차 처리"]))


BODY = "본문이 길게 이어지는 문단입니다. " * 6
EXPECTED = [(0, "돌봄 기본계획"), (1, "목 차"), (1, "Ⅰ. 추진 배경"), (2, "1. 여건"), (1, "Ⅱ. 추진 과제"), (2, "1. 여건"), (2, "2. 확대")]


@pytest.mark.parametrize(
    "entries",
    [
        ["Ⅰ. 추진 배경", "Ⅱ. 추진 과제"],
        ["Ⅰ. 추진배경 ······ 1", "1. 여건 ······ 1", "Ⅱ. 추진과제 ······ 5", "1. 여건 ······ 5", "2. 확대 ······ 7"],
        ["Ⅰ. 추진 배경", "1. 여건", "Ⅱ. 추진 과제", "1. 여건", "2. 확대"],
        ["Ⅰ. 추진 배경<hp:tab/>1<hp:lineBreak/>Ⅱ. 추진 과제<hp:tab/>5"],
        [],
    ],
)
def test_hwpx_body_is_not_under_toc(tmp_path, entries):
    big = lambda t: p(t, 0, 1)  # noqa: E731
    hwpx(
        tmp_path / "a.hwpx",
        big("돌봄 기본계획") + big("목 차") + "".join(map(big, entries))
        + big("Ⅰ. 추진 배경") + p(BODY) + big("1. 여건") + p(BODY) + big("Ⅱ. 추진 과제") + p(BODY) + big("1. 여건") + p(BODY) + big("2. 확대") + p(BODY),
    )
    doc = parse(tmp_path / "a.hwpx")
    assert outline(doc) == EXPECTED
    assert not any("목 차" in c.headings for c in Chunker(count_tokens=len).chunk(doc) if "길게 이어지는" in c.content)


def test_toc_larger_than_body_headings_and_document_starting_with_it():
    def h(t, size):
        return Block("heading", t, font_size=size)

    blocks = [h("목 차", 28), Block("table", rows=[["Ⅰ", "배경", "1"], ["Ⅱ", "과제", "3"]]), h("Ⅰ. 배경", 20), Block("text", BODY), h("Ⅱ. 과제", 20)]
    assign_levels(blocks)
    assert outline(Document(blocks)) == [(1, "목 차"), (1, "Ⅰ. 배경"), (1, "Ⅱ. 과제")]


def test_only_toc_heading():
    blocks = [Block("heading", "목차"), Block("text", "내용")]
    assign_levels(blocks)
    assert blocks[0].level == 1


def test_repeated_subheadings_after_toc_stay_headings():
    def h(t):
        return Block("heading", t)

    body = Block("text", BODY)
    blocks = [h("목차"), h("Ⅰ. 개요"), h("1. 배경"), body, h("2. 방향"), body, h("Ⅱ. 과제"), h("1. 배경"), body, h("2. 방향")]
    assign_levels(blocks)
    assert [b.level for b in blocks if b.kind == "heading"] == [1, 1, 2, 2, 1, 2, 2]


def test_order_word_without_entries_keeps_children():
    blocks = [Block("heading", "순서", level=1), Block("heading", "준비", level=2), Block("text", BODY)]
    assign_levels(blocks)
    assert [b.level for b in blocks[:2]] == [1, 2]
