"""PDF 글자 위치로 숫자 표의 행을 검사하고 다시 만드는 규칙."""
from layout_chunker.readers.pdf_tables import lines_in, looks_like_table, number_lines, rebuild, row_problems, split_fused

BOX = (0, 0, 1000, 1000)


def words(table, step=60, width=40, gap=20):
    """[[글, ...], ...] 을 일정한 간격으로 놓는다. 빈 글은 건너뛴다."""
    return [(t, c * step, r * gap, c * step + width, r * gap + 12) for r, row in enumerate(table) for c, t in enumerate(row) if t]


TABLE = [
    ["", "수출액", "증감률", "비중"],
    ["일본", "1,538.1", "2.4", "15.1"],
    ["중화권", "2,806.0", "-3.1", "27.6"],
    ["중국", "2,028.1", "-5.0", "19.9"],
]
LINES = lines_in(words(TABLE), BOX)


def test_good_table_has_no_problem():
    assert number_lines(LINES) == [1, 2, 3]
    assert row_problems(LINES, TABLE) == (3, 0)


def test_shifted_values_and_labels_are_found():
    values = [TABLE[0], ["일본", "2,806.0", "2.4", "15.1"], ["중화권", "1,538.1", "-3.1", "27.6"], TABLE[3]]
    assert row_problems(LINES, values)[1] == 2
    labels = [TABLE[0], ["", *TABLE[1][1:]], ["일본", *TABLE[2][1:]], ["중화권", *TABLE[3][1:]]]
    assert row_problems(LINES, labels)[1] == 3
    assert row_problems(LINES, TABLE[:3])[1] == 1


def test_fused_rows_are_split_and_header_is_kept():
    fused = [TABLE[0], ["일본 중화권 중국", "1,538.1 2,806.0 2,028.1", "2.4 -3.1 -5.0", "15.1 27.6 19.9"]]
    assert row_problems(LINES, fused)[1] == 3
    assert split_fused(LINES, fused) == TABLE


def test_value_in_parentheses_on_second_line_stays_in_its_row():
    table = [["서울", "10.5", "20.1", "30.2"], ["", "(1.5)", "(2.5)", "(3.5)"], ["부산", "11.5", "21.1", "31.2"]]
    lines = lines_in(words(table), BOX)
    assert row_problems(lines, [["서울", "10.5 (1.5)", "20.1 (2.5)", "30.2 (3.5)"], table[2]])[1] == 0


def test_rebuild_from_positions():
    rows, n_head = rebuild(LINES)
    assert (rows, n_head) == (TABLE, 1)


def test_rebuild_columns_that_touch():
    table = [["", "9월", "10월", "11월"], ["지수", "113.36", "113.79", "113.64"], ["전월비", "0.5", "0.4", "-0.1"], ["누계비", "1.9", "1.9", "1.8"]]
    lines = lines_in(words(table, step=42, width=43), BOX)
    assert rebuild(lines) == (table, 1)


def test_header_line_with_weights_is_not_a_number_row():
    lines = lines_in(words([["", "(가중치", "75.6)", "(가중치", "338.3)"], *[["2016", "87.1", "3.8", "97.7", "-0.5"]] * 3]), BOX)
    assert number_lines(lines) == [1, 2, 3]


def test_chart_labels_are_not_a_table():
    assert looks_like_table(LINES)
    axis = lines_in(words([["5.0", "3.1", "", ""], ["2.0", "", "1.7", "2.4"], ["", "24.1", "24.4", "24.7"]]), BOX)
    assert not looks_like_table(axis)


def test_spaced_and_wrapped_names():
    table = [["", "", "지수", "전월비", "비중"], ["전", "국", "117.5", "0.3", "2.3"], ["서", "울", "116.6", "0.2", "2.1"],
             ["전월세", "", "", "", ""], ["", "", "118.1", "0.1", "2.5"], ["포함", "", "", "", ""]]
    rows, n_head = rebuild(lines_in(words(table), BOX))
    assert n_head == 1 and [r[0] for r in rows] == ["", "전 국", "서 울", "전월세 포함"]
