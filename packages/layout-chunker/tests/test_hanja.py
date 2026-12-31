"""한글과 한자를 함께 읽는 부분과, 테두리와 단 줄로 쪽을 나누는 부분. 모델 없이 확인한다."""
import numpy as np

from layout_chunker.readers.frames import join_regions, split_page
from layout_chunker.readers.hanja import Char, HanjaRecognizer, decode, has_hanja, merge
from layout_chunker.readers.paddle import _mixed_script, _rescue_scan, ocr_words


def text(chars):
    return "".join(c.text for c in chars)


def test_decode_collapses_repeats_and_blanks():
    probs = np.zeros((6, 3))
    for t, k in enumerate([1, 1, 0, 1, 2, 0]):
        probs[t, k] = 0.9
    assert [(c.text, c.pos) for c in decode(probs, ["blank", "가", "나"])] == [("가", 0.5), ("가", 3.0), ("나", 4.0)]


def test_merge_takes_each_script_from_its_own_model():
    korean = [Char("다", 20, 0.99), Char("음", 24, 0.99), Char("1", 32, 0.99)]
    hanja = [Char("改", 4, 0.99), Char("正", 8, 0.99), Char("计", 21, 0.4), Char("1", 32, 0.98), Char("條", 38, 0.99)]
    assert text(merge(korean, hanja)) == "改正다음1條"


def test_particle_misread_as_hanja_loses_to_hangul():
    korean = [Char("에", 12, 0.8)]
    hanja = [Char("室", 4, 0.99), Char("內", 8, 0.99), Char("叫", 12, 0.93)]
    assert text(merge(korean, hanja)) == "室內에"


class _Model:
    """post_op 에 정해 둔 출력을 넘기는 가짜 인식 모델"""

    class post_op:
        character = ["blank", "가", "漢"]

        def __call__(self, preds, **_):
            return None

    def __init__(self, k):
        self.k, self.calls, self.post_op = k, 0, _Model.post_op()

    def __call__(self, images, **_):
        self.calls += 1
        for _ in images:
            probs = np.zeros((1, 40, 3))
            probs[..., 0] = 1
            for t in range(2, 40, 4):
                probs[0, t] = [0, 0, 0]
                probs[0, t, self.k] = 0.99
            self.post_op([probs])
            yield {"rec_text": "가" * 10, "rec_score": 0.99}


def test_plain_korean_lines_never_load_the_hanja_model():
    loaded = []
    rec = HanjaRecognizer(_Model(1), lambda: loaded.append(1))
    line = np.zeros((48, 320, 3), np.uint8)
    assert [r["rec_text"] for r in rec([line, line])] == ["가" * 10] * 2
    assert [r["rec_text"] for r in rec(line)] == ["가" * 10]  # 표 모델은 이미지 하나를 그대로 넘긴다
    assert not loaded


def test_has_hanja_needs_two_sure_characters():
    assert not has_hanja([Char("一", 1, 0.99), Char("口", 5, 0.5)], [])
    assert has_hanja([Char("江", 1, 0.99), Char("原", 5, 0.99)], [])


def test_faint_hangul_read_as_hanja_is_not_counted():
    korean = [Char("도", 1, 0.8), Char("록", 5, 0.7), Char("한", 9, 0.99)]
    assert not has_hanja([Char("圣", 1, 0.99), Char("号", 5, 0.99), Char("难", 9, 0.95)], korean)


V = [(100, 100, 106, 1300), (900, 100, 906, 1300)]  # 좌우 테두리


def test_split_follows_column_rules_and_full_width_bands():
    regions = split_page([*V, (500, 100, 504, 400), (500, 700, 504, 1300)], [], 1000, 1400)
    assert [(r[0] < 200, r[2] > 800, r[1]) for r in regions] == [
        (True, False, 100), (False, True, 100), (True, True, 400), (True, False, 700), (False, True, 700)]


def test_ruled_table_and_unframed_page_are_left_alone():
    grid = [(300, 100, 304, 1300), (500, 100, 504, 1300), (700, 100, 704, 1300)]
    assert split_page([*V, *grid], [], 1000, 1400) == []
    assert split_page(V, [], 1000, 1400) == []
    assert split_page([(500, 100, 504, 1300)], [], 1000, 1400) == []


def _ocr(lines):
    return {"rec_texts": [t for t, *_ in lines], "rec_scores": [0.99] * len(lines), "rec_boxes": [b for _, *b in lines],
            "rec_polys": [[[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]]] for _, *b in lines]}


def test_join_regions_moves_boxes_to_page_coordinates():
    part = {"parsing_res_list": [{"block_label": "text", "block_content": "가", "block_bbox": [20, 40, 60, 80]}],
            "overall_ocr_res": _ocr([("가", 20, 40, 60, 80)])}
    page = join_regions({"width": 100}, [(part, 100, 200)], 2.0)
    assert page["parsing_res_list"][0]["block_bbox"] == [110, 220, 130, 240]
    assert page["overall_ocr_res"]["rec_boxes"] == [[110, 220, 130, 240]]


def test_lost_price_table_is_rescued_row_by_row():
    rows = [("춘천", "380원", "355원", "332원"), ("원주", "386원", "361원", "338원"), ("강릉", "393원", "368원", "345원")]
    lines = [("소매가격표", 100, 50, 260, 70)] + [
        (t, 100 + 100 * c, 100 + 30 * r, 160 + 100 * c, 120 + 30 * r) for r, row in enumerate(rows) for c, t in enumerate(row)]
    res = {"parsing_res_list": [{"block_label": "text", "block_content": "소매가격표", "block_bbox": [90, 45, 270, 75]}],
           "overall_ocr_res": _ocr(lines)}
    out = _rescue_scan(res)
    assert [b["block_label"] for b in out] == ["text", "table"]
    assert "<tr><td>원주</td><td>386원</td><td>361원</td><td>338원</td></tr>" in out[1]["block_content"]


def test_nothing_is_added_when_every_line_is_already_there():
    res = {"parsing_res_list": [{"block_label": "text", "block_content": "가나다라", "block_bbox": [0, 0, 100, 20]}],
           "overall_ocr_res": _ocr([("가나다라", 0, 0, 100, 20)])}
    assert _rescue_scan(res) == res["parsing_res_list"]


def test_ocr_words_level_a_tilted_page_and_tidy_numbers():
    res = {"overall_ocr_res": {"rec_texts": ["가나다라마", "10, 175"], "rec_boxes": [[0, 0, 200, 24], [400, 8, 600, 32]],
                               "rec_polys": [[[0, 0], [200, 4], [200, 24], [0, 20]], [[400, 8], [600, 12], [600, 32], [400, 28]]]}}
    a, b = ocr_words(res)
    assert abs((a[2] + a[4]) - (b[2] + b[4])) < 1 and b[0] == "10,175"


def test_mixed_script_pages_are_recognised():
    page = lambda t: {"parsing_res_list": [{"block_label": "text", "block_content": t}]}
    assert _mixed_script(page("宿泊業法施行規則中다음과같이改正한다" * 3))
    assert not _mixed_script(page("숙박업법 시행규칙을 다음과 같이 개정한다 (改正)" * 3))
