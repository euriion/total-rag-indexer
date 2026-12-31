"""병합된 칸의 글은 되풀이하지 않고, 원래 같은 값은 지운다고 착각하지 않는다."""
import openpyxl
from pptx import Presentation
from pptx.util import Inches

from layout_chunker import parse
from layout_chunker.model import build_grid, grow_header, split_banners


def tables(doc):
    return [(b.header_rows, b.rows) for b in doc.blocks if b.rows]


def test_xlsx_merged_cells(tmp_path):
    wb = openpyxl.Workbook()
    w = wb.active
    long = "세로로 병합된 긴 설명은 첫 행에만 있으면 된다. " * 2 + "끝"
    for row in [
        ["지원 현황 (2024년)", "", "", "", ""],
        ["지역", "실적", "", "비고", "설명"],
        ["", "건수", "금액", "", ""],
        ["서울", 5, 5, "같음", long],
        ["", 7, 8, "x", ""],
        ["부산", 0, 0, "같음", "끝"],
        ["부산", 0, 0, "같음", "끝"],
    ]:
        w.append([c or None if c != 0 else 0 for c in row])
    for area in ["A1:E1", "B2:C2", "A2:A3", "D2:D3", "E2:E3", "A4:A5", "E4:E5"]:
        w.merge_cells(area)
    wb.save(tmp_path / "a.xlsx")
    doc = parse(tmp_path / "a.xlsx")
    assert sum("지원 현황" in b.text for b in doc.blocks) == 1
    assert tables(doc) == [(2, [
        ["지역", "실적", "실적", "비고", "설명"],
        ["지역", "건수", "금액", "비고", "설명"],
        ["서울", "5", "5", "같음", long],
        ["서울", "7", "8", "x", ""],
        ["부산", "0", "0", "같음", "끝"],
        ["부산", "0", "0", "같음", "끝"],
    ])]


def test_pptx_merged_cells(tmp_path):
    p = Presentation()
    s = p.slides.add_slide(p.slide_layouts[5])
    t = s.shapes.add_table(4, 3, 0, Inches(2), Inches(8), Inches(3)).table
    for r, row in enumerate([["상품", "", "비고"], ["개인", "5", "5"], ["", "7", "x"], ["알림: 모두 같은 조건", "", ""]]):
        for c, v in enumerate(row):
            t.cell(r, c).text = v
    t.cell(0, 0).merge(t.cell(0, 1))
    t.cell(1, 0).merge(t.cell(2, 0))
    t.cell(3, 0).merge(t.cell(3, 2))
    p.save(tmp_path / "a.pptx")
    assert tables(parse(tmp_path / "a.pptx")) == [
        (1, [["상품", "", "비고"], ["개인", "5", "5"], ["개인", "7", "x"], ["알림: 모두 같은 조건", "", ""]])
    ]


def test_row_covered_only_by_merged_cells_is_dropped():
    cells = [(0, 0, 1, 1, "이름"), (0, 1, 1, 1, "값"), (1, 0, 2, 1, "가"), (1, 1, 2, 1, "1"), (3, 0, 1, 1, "가"), (3, 1, 1, 1, "1")]
    assert build_grid(cells) == [["이름", "값"], ["가", "1"], ["가", "1"]]


def test_banner_and_single_cell_table():
    assert split_banners([(0, 0, 1, 2, "제목")]) == ([], [(0, 0, 1, 2, "제목")])
    assert split_banners([(0, 0, 1, 2, "제목"), (1, 0, 1, 1, "a"), (1, 1, 1, 1, "b")]) == (["제목"], [(0, 0, 1, 1, "a"), (0, 1, 1, 1, "b")])


def test_body_row_with_label_is_not_header():
    assert grow_header([(0, 0, 1, 1, "구분"), (0, 1, 1, 2, "내용"), (1, 0, 1, 1, "신청"), (1, 1, 1, 1, "온라인"), (1, 2, 1, 1, "방문")], 1) == 1


def test_hidden_sheet_is_reported(tmp_path):
    wb = openpyxl.Workbook()
    wb.active.append(["이름", "값"])
    wb.active.append(["가", 1])
    h = wb.create_sheet("원가")
    h.append(["비밀", 1])
    h.sheet_state = "hidden"
    wb.save(tmp_path / "a.xlsx")
    doc = parse(tmp_path / "a.xlsx")
    assert "비밀" not in str(tables(doc)) and any("원가" in w for w in doc.warnings)


def test_rows_beside_a_merged_name_are_not_headers():
    cells = [(0, 0, 3, 1, "본관"), (0, 1, 1, 1, "일반"), (0, 2, 1, 1, "67"), (0, 3, 1, 1, "37"),
             (1, 1, 1, 1, "아동"), (1, 2, 1, 1, "5"), (1, 3, 1, 1, "-"),
             (2, 1, 1, 1, "참고"), (2, 2, 1, 1, "91"), (2, 3, 1, 1, "-"),
             (3, 0, 1, 1, "분관"), (3, 1, 1, 1, "일반"), (3, 2, 1, 1, "8"), (3, 3, 1, 1, "2")]
    assert grow_header(cells, 1) == 1
    assert build_grid(cells, 1)[1:3] == [["본관", "아동", "5", "-"], ["본관", "참고", "91", "-"]]


def test_year_row_under_merged_header_is_still_a_header():
    cells = [(0, 0, 2, 1, "구분"), (0, 1, 1, 2, "건수"), (1, 1, 1, 1, "2023"), (1, 2, 1, 1, "2024"),
             (2, 0, 1, 1, "가"), (2, 1, 1, 1, "1"), (2, 2, 1, 1, "2")]
    assert grow_header(cells, 1) == 2


def test_long_note_beside_the_header_appears_once():
    note = "이 자금은 명절을 앞두고 어려움을 겪는 기업에 특별히 지원하는 것으로, 한도와 금리는 은행마다 다를 수 있습니다."
    cells = [(0, 0, 1, 1, "은행"), (0, 1, 1, 1, "금액"), (0, 2, 3, 1, note), (1, 0, 1, 1, "가"), (1, 1, 1, 1, "10"),
             (2, 0, 1, 1, "나"), (2, 1, 1, 1, "20")]
    n = grow_header(cells, 1)
    assert n == 1 and sum(note in c for r in build_grid(cells, n) for c in r) == 1
