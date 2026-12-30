import zipfile
from types import SimpleNamespace

import pytest

from layout_chunker import parse
from layout_chunker.readers.hwpx import read_hwpx
from layout_chunker.readers.paddle import apply_bookmarks, from_paddle, table_from_html

NS = 'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"'


def outline(doc):
    return [(b.level, b.text) for b in doc.blocks if b.kind in ("title", "heading")]


def hwpx(path, body, header=""):
    head = f"""<hh:head {NS}><hh:charPr id="0" height="1000"/><hh:charPr id="1" height="1600"><hh:bold/></hh:charPr>
      <hh:paraPr id="0"><hh:heading type="NONE" idRef="0" level="0"/></hh:paraPr>
      <hh:paraPr id="1"><hh:heading type="OUTLINE" idRef="0" level="0"/></hh:paraPr>
      <hh:paraPr id="2"><hh:heading type="OUTLINE" idRef="0" level="1"/></hh:paraPr>
      <hh:numbering id="1" start="0"><hh:paraHead start="1" level="1" numFormat="DIGIT">제^1장</hh:paraHead>
      <hh:paraHead start="1" level="2" numFormat="HANGUL_SYLLABLE">^2.</hh:paraHead></hh:numbering></hh:head>"""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Contents/header.xml", head)
        z.writestr("Contents/section0.xml", f"<hs:sec {NS}>{body}</hs:sec>")


def p(text, para=0, char=0):
    return f'<hp:p paraPrIDRef="{para}"><hp:run charPrIDRef="{char}"><hp:t>{text}</hp:t></hp:run></hp:p>'


def tc(r, c, text, rs=1, cs=1):
    return f'<hp:tc><hp:subList>{p(text)}</hp:subList><hp:cellAddr rowAddr="{r}" colAddr="{c}"/><hp:cellSpan rowSpan="{rs}" colSpan="{cs}"/></hp:tc>'


def test_hwpx_outline_numbers_and_table(tmp_path):
    f = tmp_path / "a.hwpx"
    table = f'<hp:p paraPrIDRef="0"><hp:run charPrIDRef="0"><hp:tbl><hp:tr>{tc(0,0,"구분",1,2)}{tc(0,2,"값")}</hp:tr><hp:tr>{tc(1,0,"A",2)}{tc(1,1,"a")}{tc(1,2,"1")}</hp:tr><hp:tr>{tc(2,1,"b")}{tc(2,2,"2")}</hp:tr></hp:tbl></hp:run></hp:p>'
    hwpx(f, p("총칙", 1) + p("목적", 2) + p("본문입니다.") + p("범위", 2) + p("보칙", 1) + p("시행", 2) + p("긴 개요 문장은 제목이 아니라 본문으로 처리한다.", 2) + table)
    doc = parse(f)
    assert outline(doc) == [(1, "제1장 총칙"), (2, "가. 목적"), (2, "나. 범위"), (1, "제2장 보칙"), (2, "가. 시행")]
    t = next(b for b in doc.blocks if b.kind == "table")
    assert t.rows == [["구분", "", "값"], ["A", "a", "1"], ["A", "b", "2"]]


def test_hwpx_bold_headings_without_outline(tmp_path):
    f = tmp_path / "a.hwpx"
    hwpx(f, p("운영 계획", 0, 1) + p("Ⅰ. 개요", 0, 1) + p("본문이 길게 이어지는 문단입니다. " * 5) + p("1. 배경", 0, 1) + p("본문입니다."))
    assert outline(parse(f)) == [(0, "운영 계획"), (1, "Ⅰ. 개요"), (2, "1. 배경")]


def box(*cells):
    return '<hp:p paraPrIDRef="0"><hp:run charPrIDRef="0"><hp:tbl><hp:tr>' + "".join(tc(0, i, c) for i, c in enumerate(cells)) + "</hp:tr></hp:tbl></hp:run></hp:p>"


def test_hwpx_government_style_without_outline(tmp_path):
    f = tmp_path / "a.hwpx"
    body = "본문이 길게 이어지는 문단입니다. " * 6
    hwpx(f, p("돌봄 통합지원 기본계획", 0, 1) + p("2025. 12. 31.(수)", 0, 1) + box("Ⅰ", "", "추진 배경") + p("□ 정책 여건", 0, 1)
         + p("ㅇ 고령 인구 증가", 0, 1) + p(body) + p("□ 그간의 성과", 0, 1) + p(body) + box("Ⅱ", "추진 과제") + p("1. 제도 정비", 0, 1) + p(body) + box("참고 1", "주요 일정") + p(body))
    assert outline(parse(f)) == [(0, "돌봄 통합지원 기본계획"), (1, "Ⅰ. 추진 배경"), (2, "□ 정책 여건"), (2, "□ 그간의 성과"),
                                 (1, "Ⅱ. 추진 과제"), (2, "1. 제도 정비"), (1, "참고 1 주요 일정")]


def test_hwpx_encrypted(tmp_path):
    f = tmp_path / "a.hwpx"
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("META-INF/manifest.xml", "<m><encryption-data/></m>")
    with pytest.raises(ValueError, match="암호"):
        read_hwpx(f)


def test_txt_cp949_headings_vs_list(tmp_path):
    f = tmp_path / "a.txt"
    f.write_bytes("사내 규정\n\n1. 목적\n이 문서는 목적을 정한다.\n2. 품목\n1) 사과\n2) 배\n3) 감\n".encode("cp949"))
    doc = parse(f)
    assert outline(doc) == [(0, "사내 규정"), (1, "1. 목적"), (1, "2. 품목")]
    assert [b.text for b in doc.blocks if b.kind == "list_item"] == ["1) 사과", "2) 배", "3) 감"]


def page(i, *items):
    return {"page_index": i, "width": 1000, "height": 1400, "parsing_res_list": [
        {"block_label": lb, "block_content": t, "block_bbox": [100, y, 900, y + h]} for lb, t, y, h in items]}


def test_paddle_mapping():
    doc = from_paddle([
        page(0, ("header", "머리말", 10, 20), ("doc_title", "사업 계획", 50, 60), ("paragraph_title", "1. 개요", 150, 40), ("text", "문단이 다음 쪽으로", 200, 30), ("number", "1", 1380, 10)),
        page(1, ("text", "이어진다.", 50, 30), ("table", "<table><tr><td>가</td><td>나</td></tr><tr><td>1</td><td>2</td></tr></table>", 100, 90)),
    ])
    assert [b.kind for b in doc.blocks] == ["title", "heading", "text", "table"]
    joined = doc.blocks[2]
    assert joined.text == "문단이 다음 쪽으로 이어진다." and (joined.page, joined.page_end) == (1, 2)
    apply_bookmarks(doc.blocks, [("1.개요", 2, 0)])
    assert doc.blocks[1].level == 2


def test_paddle_joins_table_across_pages_and_fixes_ocr_spacing():
    t = lambda *rows: "<table>" + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>"
    doc = from_paddle([
        page(0, ("paragraph_title", "제 1 장 총칙", 10, 30), ("text", "적용한다.다만,별도로 1.5배", 50, 30), ("table", t(("가", "나"), (1, 2)), 100, 90)),
        page(1, ("table", t(("가", "나"), (3, 4)), 10, 90)),
        page(2, ("table", t((5, 6)), 10, 90), ("table", t(("다", "라"), (7, 8)), 200, 90)),
    ])
    assert [b.text for b in doc.blocks[:2]] == ["제1장 총칙", "적용한다. 다만, 별도로 1.5배"]
    tables = [b for b in doc.blocks if b.rows]
    assert tables[0].rows == [["가", "나"], ["1", "2"], ["3", "4"], ["5", "6"]] and (tables[0].page, tables[0].page_end) == (1, 3)
    assert len(tables) == 2


def test_paddle_recovers_boxed_title_from_header():
    def row(i, *cells):
        return {"page_index": i, "width": 1000, "height": 1400, "parsing_res_list": [
            {"block_label": lb, "block_content": t, "block_bbox": b} for lb, t, b in cells]}
    body = ("text", "본문입니다.", [100, 300, 900, 330])
    doc = from_paddle([
        row(0, ("header", "월간 보고", [400, 5, 600, 20]), ("header", "참고 1", [100, 50, 200, 90]), ("header", "사고 현황", [220, 50, 500, 90]), body),
        row(1, ("header", "월간 보고", [400, 5, 600, 20]), ("paragraph_title", "2", [100, 50, 140, 90]), ("paragraph_title", "추진 과제", [160, 50, 500, 90]), body),
    ])
    assert [b.text for b in doc.blocks if b.kind == "heading"] == ["참고 1 사고 현황", "2. 추진 과제"]


def test_table_uses_exact_text_only_when_cells_match():
    src = "<table><tr><td></td><td>오독</td></tr><tr><td>1</td><td>2</td></tr></table>"
    assert table_from_html(src, ["부서", "정답", "", "3"])[0] == [["부서", "정답"], ["1", "3"]]
    assert table_from_html(src, ["부서"])[0] == [["", "오독"], ["1", "2"]]


def test_html_table_spans():
    rows, n = table_from_html("<table><tr><td colspan=2>합</td><td rowspan=2>비고</td></tr><tr><td>a</td><td>b</td></tr><tr><td>1</td><td>2</td><td>3</td></tr></table>")
    assert n == 2 and rows == [["합", "합", "비고"], ["a", "b", "비고"], ["1", "2", "3"]]


def test_documentai_engine_splits_pdf_and_maps_blocks(tmp_path):
    documentai = pytest.importorskip("google.cloud.documentai")
    pdfium = pytest.importorskip("pypdfium2")
    from layout_chunker.readers.documentai import DocumentAIEngine

    L = documentai.Document.DocumentLayout
    B = L.DocumentLayoutBlock
    text = lambda t, kind="paragraph", pg=1, kids=(): B(text_block=B.LayoutTextBlock(text=t, type_=kind, blocks=kids), page_span=B.LayoutPageSpan(page_start=pg, page_end=pg))
    cell = lambda t: B.LayoutTableCell(blocks=[text(t)], row_span=1, col_span=1)
    table = B(table_block=B.LayoutTableBlock(header_rows=[B.LayoutTableRow(cells=[cell("가"), cell("나")])], body_rows=[B.LayoutTableRow(cells=[cell("1"), cell("2")])]), page_span=B.LayoutPageSpan(page_start=2, page_end=2))
    calls = []

    def process_document(request):
        calls.append(request)
        layout = L(blocks=[text("제1장 총칙", "heading-1", 1, [text("본문", pg=1), table])])
        return SimpleNamespace(document=documentai.Document(document_layout=layout))

    pdf = pdfium.PdfDocument.new()
    for _ in range(17):
        pdf.new_page(200, 200)
    f = tmp_path / "a.pdf"
    pdf.save(str(f))
    doc = parse(f, DocumentAIEngine("p", "us", "x", client=SimpleNamespace(process_document=process_document)))
    assert len(calls) == 2 and calls[0].name == "projects/p/locations/us/processors/x"
    assert outline(doc) == [(1, "제1장 총칙")] * 2
    tables = [b for b in doc.blocks if b.kind == "table"]
    assert [t.page for t in tables] == [2, 17] and tables[0].rows == [["가", "나"], ["1", "2"]]


def test_legacy_format_message(tmp_path):
    with pytest.raises(ValueError, match="변환"):
        parse(tmp_path / "a.hwp")


def test_docx_bold_only_document(tmp_path):
    docx = pytest.importorskip("docx")
    pytest.importorskip("docling")
    d = docx.Document()
    for t, bold in [("여비 규정", 1), ("제1장 총칙", 1), ("제1조(목적)", 1), ("이 규정은 목적을 정한다.", 0), ("1. 철도", 1), ("철도 운임을 지급한다.", 0), ("제2장 보칙", 1)]:
        d.add_paragraph().add_run(t).bold = bool(bold)
    f = tmp_path / "a.docx"
    d.save(str(f))
    assert outline(parse(f)) == [(0, "여비 규정"), (1, "제1장 총칙"), (2, "제1조(목적)"), (3, "1. 철도"), (1, "제2장 보칙")]


def test_documentai_is_explicit_only(tmp_path, monkeypatch):
    from layout_chunker import pipeline
    from layout_chunker.readers.documentai import DocumentAIEngine

    with pytest.raises(TypeError):
        DocumentAIEngine("p", processor_id="x")
    with pytest.raises(ValueError, match="location"):
        DocumentAIEngine("p", "", "x")

    class Broken:
        def parse(self, path):
            raise RuntimeError("ocr failed")

    # 기본 엔진이 실패하면 그대로 실패해야 하고 외부 서비스로 넘어가면 안 된다.
    monkeypatch.setattr(pipeline, "_default_engine", Broken())
    monkeypatch.setattr(DocumentAIEngine, "_process", lambda *a: pytest.fail("외부 전송"))
    with pytest.raises(RuntimeError, match="ocr failed"):
        parse(tmp_path / "a.pdf")


class FakeVisionModel:
    def __init__(self, title="기본"):
        self.title = title

    def parse(self, path):
        from layout_chunker import Block, Document
        return Document([Block("heading", "제1장 " + self.title), Block("heading", "제1조(목적)"), Block("text", "본문")])


def test_engine_is_swappable_by_config(tmp_path):
    from layout_chunker import create_engine, register_engine

    register_engine("fake", f"{__name__}:FakeVisionModel")
    assert outline(parse(tmp_path / "a.png", create_engine("fake", title="총칙"))) == [(1, "제1장 총칙"), (2, "제1조(목적)")]
    with pytest.raises(ValueError, match="모르는 엔진"):
        create_engine("없는엔진")


def test_cell_text_keeps_narrow_numbers_apart(tmp_path):
    pdfium = pytest.importorskip("pypdfium2")
    from layout_chunker.readers.paddle import PdfText

    def obj(x, t):
        return f"BT /F1 10 Tf {x} 100 Td ({t}) Tj ET\n"

    stream = (obj(20, "117.20") + obj(56, "117.57")).encode()
    parts = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
             b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
             b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream), b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, offs = b"%PDF-1.4\n", []
    for i, body in enumerate(parts, 1):
        offs.append(len(out))
        out += b"%d 0 obj" % i + body + b"endobj\n"
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offs)
    out += b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref
    f = tmp_path / "a.pdf"
    f.write_bytes(out)
    t = PdfText(f)
    # 칸 경계(x=50)가 앞 숫자의 끝자리와 겹쳐도 숫자가 쪼개지지 않는다.
    assert t.cell_text(0, [15, 90, 50, 110], 200, 200) == "117.20"
    assert t.cell_text(0, [50, 90, 95, 110], 200, 200) == "117.57"
    t.close()
