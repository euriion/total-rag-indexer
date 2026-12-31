"""페이지마다 인식 결과가 의심스러운지 판정한다.

신뢰도는 틀리게 읽고도 높게 나올 수 있어 하나만으로 판단하지 않는다. 빠르게 읽은 결과를
PDF 에 들어 있는 글자, 줄 길이, 표의 칸 구조와 서로 맞춰 본다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .readers.paddle import PdfText

_FIGURE = {"image", "chart", "seal", "header_image", "footer_image"}
_TEXT = {"text", "paragraph_title", "doc_title", "abstract", "reference"}


@dataclass(frozen=True)
class Thresholds:
    """잠정값. 직접 만든 스캔 38장과 공공 PDF 로 정했으므로 실제 문서로 다시 맞춰야 한다."""

    min_confidence: float = 0.90  # 글자 수로 가중한 평균 신뢰도
    max_weak_lines: float = 0.10  # 신뢰도 0.8 미만인 줄의 비율
    min_density: float = 0.80  # 줄 길이에 비해 읽은 글자 수. 한글 본문은 1.2 이상이다
    max_empty_blocks: float = 0.20  # 글 영역인데 읽은 내용이 없는 비율
    max_missing_text: float = 0.10  # PDF 글자 중 어느 영역에도 들지 않은 비율
    max_dropped_ocr: float = 0.10  # 스캔에서 OCR 이 읽은 글자 중 결과에 없는 비율
    max_text_in_figures: float = 0.30  # PDF 글자 중 그림으로 처리된 비율
    max_stray_table_words: float = 0.10  # 표 안의 낱말 중 한 칸에 딱 들지 않는 비율


def usable_text_layer(res: dict, pdf_text: PdfText | None) -> bool:
    """이 쪽에 PDF 글자를 쓸 수 있는가. 쪽을 돌려서 읽었으면 좌표가 맞지 않아 쓸 수 없다."""
    angle = (res.get("doc_preprocessor_res") or {}).get("angle")
    return pdf_text is not None and angle not in (90, 180, 270) and pdf_text.has_text(res["page_index"] or 0)


def confidence(res: dict) -> float:
    """글자 수로 가중한 평균 신뢰도."""
    ocr = res.get("overall_ocr_res") or {}
    texts, scores = ocr.get("rec_texts") or [], ocr.get("rec_scores") or []
    return sum(float(s) * len(t) for s, t in zip(scores, texts)) / max(sum(map(len, texts)), 1)


def text_coverage(res: dict, pdf_text: PdfText) -> tuple[float, float]:
    """(어느 영역에도 없는 글자 비율, 그림 영역에만 있는 글자 비율)"""
    page, size = res["page_index"] or 0, (res["width"], res["height"])
    words = pdf_text.words_in_pixels(page, *size)
    total = missing = figure = 0
    for text, x, y in words:
        total += len(text)
        labels = {
            b["block_label"] for b in res["parsing_res_list"]
            if b["block_bbox"][0] - 4 <= x <= b["block_bbox"][2] + 4 and b["block_bbox"][1] - 4 <= y <= b["block_bbox"][3] + 4
        }
        missing += len(text) if not labels else 0
        figure += len(text) if labels and labels <= _FIGURE else 0
    return missing / max(total, 1), figure / max(total, 1)


def dropped_ocr(res: dict) -> float:
    """OCR 이 읽었는데 결과의 어느 영역에도 없는 글자의 비율. 그림 안의 글자는 세지 않는다.

    레이아웃 모델이 글 영역을 놓치거나 표 모델이 행을 빠뜨리면 신뢰도가 높아도 글이 사라진다.
    """
    ocr = res.get("overall_ocr_res") or {}
    kept = re.sub(r"[\W_]", "", "".join(re.sub(r"<[^>]+>", "", b["block_content"] or "") for b in res["parsing_res_list"]))
    figures = [b["block_bbox"] for b in res["parsing_res_list"] if b["block_label"] in _FIGURE]
    total = dropped = 0
    for text, (x0, y0, x1, y1) in zip(ocr.get("rec_texts") or [], ocr.get("rec_boxes") if ocr.get("rec_texts") else []):
        key, x, y = re.sub(r"[\W_]", "", text), (x0 + x1) / 2, (y0 + y1) / 2
        if not key or any(f[0] <= x <= f[2] and f[1] <= y <= f[3] for f in figures):
            continue
        total += len(key)
        dropped += 0 if key in kept else len(key)
    return dropped / max(total, 1)


def table_fit(cells: list, box, words: list[tuple[str, float, float]]) -> tuple[int, int, int]:
    """표 영역의 (낱말 수, 한 칸에 딱 들지 않는 수, 어느 칸에도 없는 수)"""
    x0, y0 = min([box[0], *(c[0] for c in cells)]), min([box[1], *(c[1] for c in cells)])
    x1, y1 = max([box[2], *(c[2] for c in cells)]), max([box[3], *(c[3] for c in cells)])
    inside = stray = outside = 0
    for _, x, y in words:
        if x0 <= x <= x1 and y0 <= y <= y1:
            inside += 1
            stray += sum(c[0] + 2 <= x <= c[2] - 2 and c[1] + 2 <= y <= c[3] - 2 for c in cells) != 1
            outside += not any(c[0] <= x <= c[2] and c[1] <= y <= c[3] for c in cells)
    return inside, stray, outside


def _table_problem(res: dict, pdf_text: PdfText | None, limit: float) -> str | None:
    for t in res.get("table_res_list") or []:
        cells = t["cell_box_list"]
        n_td = len(re.findall(r"<t[dh][\s>]", t["pred_html"]))
        if n_td != len(cells):
            return f"표 구조와 칸 위치가 맞지 않음 ({n_td}칸, {len(cells)}칸)"
        if pdf_text is None or not cells:
            continue
        cx, cy = (min(c[0] for c in cells) + max(c[2] for c in cells)) / 2, (min(c[1] for c in cells) + max(c[3] for c in cells)) / 2
        # 칸이 표 아래쪽을 덮지 못한 경우도 잡도록 레이아웃 모델이 찾은 표 영역 전체를 본다.
        box = next((b["block_bbox"] for b in res["parsing_res_list"] if b["block_label"] == "table"
                    and b["block_bbox"][0] <= cx <= b["block_bbox"][2] and b["block_bbox"][1] <= cy <= b["block_bbox"][3]), cells[0])
        inside, stray, _ = table_fit(cells, box, pdf_text.words_in_pixels(res["page_index"] or 0, res["width"], res["height"]))
        if stray > 3 and stray > inside * limit:
            return f"표 안의 낱말 {inside}개 중 {stray}개가 칸에 맞지 않음"
    return None


def check_page(res: dict, pdf_text: PdfText | None = None, th: Thresholds = Thresholds()) -> tuple[list[str], dict[str, float]]:
    """PP-StructureV3 결과 한 쪽을 보고 (의심 이유, 측정값) 을 돌려준다. 이유가 없으면 믿을 만하다."""
    reasons: list[str] = []
    signals: dict[str, float] = {}

    def test(name: str, value: float, bad: bool, message: str) -> None:
        signals[name] = round(value, 3)
        if bad:
            reasons.append(message)

    digital = usable_text_layer(res, pdf_text)
    if digital:
        missing, figure = text_coverage(res, pdf_text)
        test("missing_text", missing, missing >= th.max_missing_text, f"PDF 글자의 {missing:.0%}가 결과에서 빠짐")
        test("text_in_figures", figure, figure >= th.max_text_in_figures, f"PDF 글자의 {figure:.0%}가 그림으로 처리됨")
    else:
        # 글자가 없는 스캔은 OCR 자체를 의심해야 한다.
        ocr = res.get("overall_ocr_res") or {}
        texts, scores = ocr.get("rec_texts") or [], [float(s) for s in ocr.get("rec_scores") or []]
        if texts:
            n_chars = sum(map(len, texts))
            conf = confidence(res)
            weak = sum(s < 0.8 for s in scores) / len(scores)
            expected = 0.0
            for x0, y0, x1, y1 in ocr["rec_boxes"]:
                a, b = float(x1 - x0), float(y1 - y0)
                expected += max(a, b) / max(min(a, b), 1.0)
            density = n_chars / max(expected, 1.0)
            test("confidence", conf, conf < th.min_confidence, f"글자 신뢰도가 낮음 ({conf:.2f})")
            test("weak_lines", weak, weak >= th.max_weak_lines, f"신뢰도가 낮은 줄이 {weak:.0%}")
            lost = dropped_ocr(res)
            test("dropped_ocr", lost, lost >= th.max_dropped_ocr, f"읽은 글자의 {lost:.0%}가 결과에서 빠짐")
            test("density", density, density < th.min_density, f"줄 길이에 비해 읽은 글자가 적음 ({density:.2f}), 한자나 다른 언어일 수 있음")
        blocks = [b for b in res["parsing_res_list"] if b["block_label"] in _TEXT]
        if blocks:
            empty = sum(not re.search(r"\w", b["block_content"] or "") for b in blocks) / len(blocks)
            test("empty_blocks", empty, empty >= th.max_empty_blocks, f"글 영역의 {empty:.0%}에서 읽은 내용이 없음")
    if problem := _table_problem(res, pdf_text if digital else None, th.max_stray_table_words):
        reasons.append(problem)
    return reasons, signals


def result_text(res: dict) -> str:
    return "".join(re.sub(r"<[^>]+>|\W", "", b["block_content"] or "") for b in res["parsing_res_list"] if b["block_label"] not in _FIGURE)


def check_replacement(old: dict, new: dict, pdf_text: PdfText | None = None) -> tuple[bool, str | None]:
    """다시 읽은 결과를 (쓸지, 확인이 필요한 이유) 로 돌려준다. 다시 읽었다고 무조건 낫다고 보지 않는다."""
    n_old, n_new = len(result_text(old)), len(result_text(new))
    if not n_new or n_new < n_old * 0.5:
        return False, f"PaddleOCR-VL 결과가 더 짧아 쓰지 않음 ({n_old}자, {n_new}자)"
    if usable_text_layer(old, pdf_text):
        if sum(text_coverage(new, pdf_text)) > sum(text_coverage(old, pdf_text)) + 0.05:
            return False, "PaddleOCR-VL 결과에서 빠진 글자가 더 많아 쓰지 않음"
        words = pdf_text.words_in_pixels(old["page_index"] or 0, old["width"], old["height"])
        source = " ".join(t for t, _, _ in words)
        numbers = [
            n for b in new["parsing_res_list"] if "<t" in (b["block_content"] or "")
            for n in re.findall(r"\d[\d,]*\.?\d*", re.sub(r"<[^>]+>", " ", b["block_content"]))
        ]
        wrong = [n for n in numbers if n not in source]
        if wrong:
            return True, f"표의 숫자 {len(numbers)}개 중 {len(wrong)}개가 PDF 글자와 다름 (예: {wrong[0]})"
    return True, None
