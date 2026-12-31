"""PaddleOCR 로 pdf, jpg, png 를 읽는다 (기본 엔진).

모든 쪽을 빠른 PP-StructureV3 로 읽고, 의심스러운 쪽만 PaddleOCR-VL 로 다시 읽는다.
"""
from __future__ import annotations

import re
import time
import warnings
from collections import Counter
from difflib import SequenceMatcher
from html import escape
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
from lxml import html as lxml_html

from ..headings import is_box_number, join_box_title, looks_like_heading, marker
from ..model import Block, Document, PageInfo, build_grid, grow_header
from .frames import join_regions, rules, split_page
from .hanja import HanjaRecognizer, is_hanja
from .pdf_tables import Word, lines_in, looks_like_table, rebuild, row_problems, split_fused
from ..quality import Thresholds, check_page, check_replacement, confidence, dropped_ocr, result_text, table_fit, usable_text_layer
from .paddle_vl import PaddleVLEngine

HANJA_MODEL = "PP-OCRv6_small_rec"
_SKIP = {"header", "footer", "number", "header_image", "footer_image", "image", "chart", "seal", "formula_number", "content"}
_KIND = {
    "doc_title": "title", "paragraph_title": "heading", "table": "table", "formula": "formula", "display_formula": "formula",
    "algorithm": "code", "footnote": "footnote", "vision_footnote": "footnote",
    "figure_title": "caption", "table_title": "caption", "chart_title": "caption", "figure_table_chart_title": "caption",
}


def table_from_html(source: str, texts: list[str] | None = None) -> tuple[list[list[str]], int]:
    """texts 를 주면 칸 순서대로 OCR 글자를 바꿔 넣는다. 칸 수가 다르면 쓰지 않는다."""
    root = lxml_html.fromstring(source)
    exact = iter(texts or [])
    use_exact = texts is not None and len(texts) == sum(1 for _ in root.iter("td", "th"))
    cells, taken = [], set()
    n_head = 0
    for r, tr in enumerate(root.iter("tr")):
        c = 0
        tds = [x for x in tr if x.tag in ("td", "th")]
        if tds and all(x.tag == "th" for x in tds) and n_head == r:
            n_head = r + 1
        for td in tds:
            while (r, c) in taken:
                c += 1
            rs, cs = int(td.get("rowspan") or 1), int(td.get("colspan") or 1)
            taken.update((rr, cc) for rr in range(r, r + rs) for cc in range(c, c + cs))
            own = " ".join(td.text_content().split())
            cells.append((r, c, rs, cs, (" ".join(next(exact).split()) or own) if use_exact else own))
            c += cs
    n_head = n_head or max((c[2] for c in cells if c[0] == 0), default=1)
    n_head = grow_header(cells, n_head)
    return build_grid(cells, n_head), n_head


class PdfText:
    """PDF 에 글자가 들어 있으면 OCR 결과 대신 그 글자를 쓴다. 목차(북마크)도 여기서 읽는다."""

    def __init__(self, path: str | Path):
        import pypdfium2 as pdfium

        self.pdf = pdfium.PdfDocument(str(path))
        self._pages: dict[int, tuple[Any, Any]] = {}
        self._cache: dict[int, tuple[Any, list]] = {}

    def text(self, page: int, bbox, width: float, height: float) -> str:
        if page not in self._pages:
            p = self.pdf[page]
            self._pages[page] = (p, p.get_textpage())
        p, tp = self._pages[page]
        w, h = p.get_size()
        sx, sy = w / width, h / height
        x0, y0, x1, y1 = bbox
        raw = tp.get_text_bounded(left=x0 * sx - 1, bottom=h - y1 * sy - 1, right=x1 * sx + 1, top=h - y0 * sy + 1)
        text = raw.replace("\r\n", "\n").replace("\ufffe", "").strip()
        bad = sum(ch == "\ufffd" or "\ue000" <= ch <= "\uf8ff" for ch in text)
        return "" if bad > len(text) * 0.05 else text  # 글꼴 정보가 깨진 PDF 는 OCR 을 쓴다

    def _words(self, page: int):
        """쪽의 글자를 띄어쓰기, 줄 바뀜, 넓은 간격에서 끊은 낱말과 그 중심 좌표로 묶는다."""
        import pypdfium2.raw as pdfium_c

        if page not in self._cache:
            p = self.pdf[page]
            tp = p.get_textpage()
            words: list[list] = []  # [글자, 왼쪽, 아래, 오른쪽, 위]
            fresh = True
            for i in range(tp.count_chars()):
                ch = chr(pdfium_c.FPDFText_GetUnicode(tp, i))
                if ch.isspace() or "\ue000" <= ch <= "\uf8ff":
                    fresh = True
                    continue
                x0, y0, x1, y1 = tp.get_charbox(i, loose=True)
                w = words[-1] if words else None
                size = max(y1 - y0, 1)
                if fresh or abs((y0 + y1) - (w[2] + w[4])) > size or not -size < x0 - w[3] < 0.5 * size:
                    words.append([ch, x0, y0, x1, y1])
                else:
                    w[0], w[1], w[2], w[3], w[4] = w[0] + ch, min(w[1], x0), min(w[2], y0), max(w[3], x1), max(w[4], y1)
                fresh = False
            self._cache[page] = (p.get_size(), [tuple(w) for w in words])
        return self._cache[page]

    def has_text(self, page: int) -> bool:
        return sum(len(t) for t, *_ in self._words(page)[1]) >= 10

    def words_in_pixels(self, page: int, width: float, height: float) -> list[tuple[str, float, float]]:
        """낱말과 그 중심을 인식에 쓴 이미지의 좌표로 돌려준다."""
        return [(t, (x0 + x1) / 2, (y0 + y1) / 2) for t, x0, y0, x1, y1 in self.word_boxes(page, width, height)]

    def word_boxes(self, page: int, width: float, height: float) -> list[Word]:
        """낱말과 (왼쪽, 위, 오른쪽, 아래). 좌표는 인식에 쓴 이미지 기준이다."""
        (w, h), words = self._words(page)
        sx, sy = width / w, height / h
        return [(t, x0 * sx, (h - y1) * sy, x1 * sx, (h - y0) * sy) for t, x0, y0, x1, y1 in words]

    def image(self, page: int, width: int):
        p = self.pdf[page]
        return p.render(scale=width / p.get_size()[0]).to_numpy()

    def cell_text(self, page: int, bbox, width: float, height: float) -> str:
        """중심이 칸 안에 있는 낱말만 모은다. 좁은 숫자 칸에서 옆 칸 숫자가 섞이거나 잘리지 않게 한다."""
        (w, h), words = self._words(page)
        x0, x1 = bbox[0] * w / width, bbox[2] * w / width
        top, bottom = h - bbox[1] * h / height, h - bbox[3] * h / height
        return " ".join(t for t, a, c, b, d in words if x0 <= (a + b) / 2 <= x1 and bottom <= (c + d) / 2 <= top)

    def bookmarks(self) -> list[tuple[str, int, int | None]]:
        out = []
        for b in self.pdf.get_toc():
            dest = b.get_dest()
            out.append((b.get_title() or "", b.level + 1, dest.get_index() if dest else None))
        return out

    def close(self) -> None:
        self.pdf.close()


def _covered(words: list[str], text: str) -> float:
    """words 의 글자 중 text 에 있는 낱말의 비율"""
    keys, text = [re.sub(r"[\W_]", "", w) for w in words], re.sub(r"[\W_]", "", text)
    return sum(len(k) for k in keys if k in text) / max(sum(map(len, keys)), 1)


def _cell_texts(res: dict, box, page: int, pdf_text: PdfText, html: str) -> list[str] | None:
    """표 영역 안에서 찾은 칸 위치마다 PDF 에 들어 있는 글자를 읽는다."""
    for t in res.get("table_res_list") or []:
        cells = t["cell_box_list"]
        if not cells:
            continue
        cx = (min(c[0] for c in cells) + max(c[2] for c in cells)) / 2
        cy = (min(c[1] for c in cells) + max(c[3] for c in cells)) / 2
        if box[0] <= cx <= box[2] and box[1] <= cy <= box[3]:
            texts = [pdf_text.cell_text(page, c, res["width"], res["height"]) for c in cells]
            words = pdf_text.words_in_pixels(page, res["width"], res["height"])
            inside, stray, outside = table_fit(cells, box, words)
            if outside > inside * 0.03 or stray > inside * 0.10:
                # 칸 위치가 어긋나 PDF 글자를 옮기면 글이 빠지거나 겹친다. OCR 이 표의 글을 비슷하게라도 읽었으면 OCR 을 쓴다.
                source = [w for w, x, y in words if box[0] <= x <= box[2] and box[1] <= y <= box[3]]
                if _covered(source, re.sub(r"<[^>]+>", "", html)) >= _covered(source, "".join(texts)) - 0.1:
                    return None
            return texts if any(texts) else None
    return None


def _table_rows(res: dict, item: dict, page: int, pdf_text: PdfText | None) -> tuple[list[list[str]], int, int, int]:
    """(행 목록, 머리글 행 수, PDF 의 숫자 줄 수, 그중 결과에서 흩어지거나 섞인 줄 수)"""
    content, box = item["block_content"], item["block_bbox"]
    if item.get("rebuilt"):
        lines = lines_in(pdf_text.word_boxes(page, res["width"], res["height"]), box)
        rows, n_head = rebuild(lines)
        return rows, n_head, *row_problems(lines, rows)
    if pdf_text is None:
        rows, n_head = table_from_html(content)
        return _checked_scan_table(ocr_words(res), box, rows, n_head)
    rows, n_head = table_from_html(content, _cell_texts(res, box, page, pdf_text, content))
    lines = lines_in(pdf_text.word_boxes(page, res["width"], res["height"]), box)
    total, bad = row_problems(lines, rows)
    if bad and (split := split_fused(lines, rows)) and not row_problems(lines, split)[1]:
        return split, n_head, total, 0
    if bad and (made := rebuild(lines, [c for t in res.get("table_res_list") or [] for c in t["cell_box_list"]])) and (left := row_problems(lines, made[0])[1]) < bad:
        (rows, n_head), bad = made, left
    return rows, n_head, total, bad


def ocr_words(res: dict) -> list[Word]:
    """스캔에서 OCR 이 읽은 글과 위치. 종이가 기울었으면 같은 줄이 같은 높이가 되게 맞춘다."""
    ocr = res.get("overall_ocr_res") or {}
    if not ocr.get("rec_texts"):
        return []
    slopes = sorted((float(p[1][1]) - float(p[0][1])) / (float(p[1][0]) - float(p[0][0]))
                    for p in ocr.get("rec_polys") if len(p) == 4 and float(p[1][0]) - float(p[0][0]) > 100) if ocr.get("rec_polys") is not None else []
    tilt = slopes[len(slopes) // 2] if slopes else 0.0
    out = []
    for text, box in zip(ocr["rec_texts"], ocr["rec_boxes"]):
        x0, y0, x1, y1 = (float(v) for v in box)
        lift = tilt * (x0 + x1) / 2
        if text.strip():
            out.append((_tidy_number(" ".join(text.split())), x0, y0 - lift, x1, y1 - lift))
    return out


def _tidy_number(text: str) -> str:
    """OCR 이 숫자의 쉼표 뒤에 넣은 띄어쓰기를 없앤다: 10, 175 -> 10,175"""
    return re.sub(r"(?<=\d),\s+(?=\d{3}(?!\d))", ",", text)


_SCAN_SHARE = 0.25  # 스캔에서는 '원 인 철' 처럼 벌린 이름이 글자마다 떨어져 읽힌다


def _checked_scan_table(words: list[Word], box, rows: list[list[str]], n_head: int) -> tuple[list[list[str]], int, int, int]:
    """OCR 이 읽은 줄이 표에서도 한 행인지 보고, 섞였으면 OCR 의 위치로 행을 다시 만든다."""
    rows = [[_tidy_number(c) for c in r] for r in rows]
    lines = lines_in(words, box)
    total, bad = row_problems(lines, rows, _SCAN_SHARE)
    if bad:
        if (split := split_fused(lines, rows, _SCAN_SHARE)) and not row_problems(lines, split, _SCAN_SHARE)[1]:
            return split, n_head, total, 0
        if (made := rebuild(lines, share=_SCAN_SHARE)) and (left := row_problems(lines, made[0], _SCAN_SHARE)[1]) < bad:
            return *made, total, left
    return rows, n_head, total, bad


def _rescue_scan(res: dict) -> list[dict]:
    """스캔에서 레이아웃 모델이 놓친 줄을 되살리고, 글로 잘못 본 숫자 표를 표로 바꾼 블록 목록"""
    blocks, words = list(res["parsing_res_list"]), ocr_words(res)
    raw = [(b,) for t, b in zip((res.get("overall_ocr_res") or {}).get("rec_texts") or [], (res.get("overall_ocr_res") or {}).get("rec_boxes") if words else []) if t.strip()]
    if not words:
        return blocks

    def inside(b, box) -> bool:
        x, y = (float(box[0]) + float(box[2])) / 2, (float(box[1]) + float(box[3])) / 2
        return b[0] - 3 <= x <= b[2] + 3 and b[1] - 3 <= y <= b[3] + 3

    def as_table(members: list[int]) -> str | None:
        lines = lines_in([words[i] for i in members], [float("-inf")] * 2 + [float("inf")] * 2)
        if not looks_like_table(lines, _SCAN_SHARE):
            return None
        rows, _ = rebuild(lines, share=_SCAN_SHARE)
        return "<table>" + "".join("<tr>" + "".join(f"<td>{escape(c)}</td>" for c in r) + "</tr>" for r in rows) + "</table>"

    kept = "".join(re.sub(r"<[^>]+>|\s", "", b["block_content"] or "") for b in blocks)
    lost = [i for i, (box,) in enumerate(raw) if not any(inside(b["block_bbox"], box) for b in blocks)
            and re.search(r"\w{2}", words[i][0]) and re.sub(r"\s", "", words[i][0]) not in kept]
    for k, b in enumerate(blocks):
        if b["block_label"] == "text" and (html := as_table([i for i, (box,) in enumerate(raw) if inside(b["block_bbox"], box)])):
            blocks[k] = {**b, "block_label": "table", "block_content": html}
    # 가까이 모인 줄끼리 묶어 바로 위 블록 다음에 넣는다.
    groups: list[tuple[list[float], list[int]]] = []
    for i in sorted(lost, key=lambda i: float(raw[i][0][1])):
        x0, y0, x1, y1 = (float(v) for v in raw[i][0])
        near = next((g for g in groups if y0 - g[0][3] < 1.5 * (y1 - y0) and x0 - g[0][2] < 6 * (y1 - y0) and g[0][0] - x1 < 6 * (y1 - y0)), None)
        if near:
            near[0][:] = [min(near[0][0], x0), min(near[0][1], y0), max(near[0][2], x1), max(near[0][3], y1)]
            near[1].append(i)
        else:
            groups.append(([x0, y0, x1, y1], [i]))
    for box, members in groups:
        html = as_table(members)
        text = "\n".join(" ".join(w[0] for w in ln) for ln in lines_in([words[i] for i in members], [float("-inf")] * 2 + [float("inf")] * 2))
        above = [k for k, b in enumerate(blocks) if b["block_bbox"][1] <= box[1] and min(b["block_bbox"][2], box[2]) - max(b["block_bbox"][0], box[0]) > 0]
        at = max(above, key=lambda k: blocks[k]["block_bbox"][3]) + 1 if above else 0
        blocks.insert(at, {"block_label": "table" if html else "text", "block_content": html or text, "block_bbox": box})
    return blocks


def _tables_in_figures(res: dict, page: int, pdf_text: PdfText) -> list[dict]:
    """레이아웃 모델이 차트나 그림으로 잘못 본 숫자 표를 표로 바꾼 블록 목록"""
    out, words = [], None
    for b in res["parsing_res_list"]:
        if b["block_label"] in ("chart", "image"):
            words = words or pdf_text.word_boxes(page, res["width"], res["height"])
            lines = lines_in(words, b["block_bbox"])
            if looks_like_table(lines):
                rows, _ = rebuild(lines)
                cells = "".join("<tr>" + "".join(f"<td>{escape(c)}</td>" for c in r) + "</tr>" for r in rows)
                b = {**b, "block_label": "table", "block_content": f"<table>{cells}</table>", "rebuilt": True}
        out.append(b)
    return out


def mixed_rows(res: dict, pdf_text: PdfText | None) -> tuple[int, int, bool]:
    """(이 쪽의 표에 있는 숫자 줄 수, 고친 뒤에도 흩어지거나 섞인 줄 수, 모든 표의 숫자 줄이 PDF 와 맞는가)"""
    if not usable_text_layer(res, pdf_text):
        pdf_text = None
    else:
        res = {**res, "parsing_res_list": _tables_in_figures(res, res["page_index"] or 0, pdf_text)}
    found = [
        _table_rows(res, b, res["page_index"] or 0, pdf_text)[2:]
        for b in res["parsing_res_list"] if b["block_label"] == "table" and "<t" in (b["block_content"] or "")
    ]
    return sum(f[0] for f in found), sum(f[1] for f in found), pdf_text is not None and bool(found) and all(n >= 3 and not bad for n, bad in found)


def _mixed_script(res: dict) -> bool:
    text = result_text(res)
    hanja = sum(map(is_hanja, text))
    return hanja >= 20 and hanja >= 0.05 * len(text) and any("가" <= c <= "힣" for c in text)


def _same_row(a, b) -> bool:
    return min(a[3], b[3]) - max(a[1], b[1]) > 0.5 * min(a[3] - a[1], b[3] - b[1])


def _left_number(number: dict, title: dict) -> bool:
    a, b = number["block_bbox"], title["block_bbox"]
    return title["block_label"] in ("header", "paragraph_title") and is_box_number(number["block_content"] or "") and _same_row(a, b) and a[2] <= b[0] + 5


_PAGE_TITLE = re.compile(r"[\[【<〈][^\]】>〉]*[가-힣]{2}[^\]】>〉]*[\]】>〉]$|\d{1,2}(?:-\d{1,2})?[.．]\s*[가-힣][^\n]{3,60}$")


def _table_follows(items: list[dict]) -> bool:
    return any(b["block_label"] == "table" for b in items[:4])


def _reports_values(text: str) -> bool:
    """'물가지수는 전월대비 0.3%, 전년동월대비 2.3% 각각 상승' 처럼 결과를 알리는 문장은 제목이 아니다."""
    if len(re.findall(r"\d[\d,.]*\s*%", text)) >= 2:
        return True
    return bool(re.search(r"[가-힣)*][은는]\s.{0,60}\d.*(?:증가|감소|상승|하락|보합|확대|축소|기록)", text))


def _unwrap_headers(pages: list[dict]) -> None:
    """쪽 위쪽의 '참고 1 | 사고 현황' 같은 제목 상자를 머리말로 잘못 본 것을 되돌린다.

    같은 글이 두 쪽 이상에 나오면 진짜 머리말이므로 그대로 둔다. 번호 상자와 그 오른쪽 제목은 한 줄로 잇는다.
    """
    seen: Counter[str] = Counter(
        _norm(b["block_content"] or "") for r in pages for b in r["parsing_res_list"] if b["block_label"] == "header"
    )
    for res in pages:
        items = list(res["parsing_res_list"])
        out: list[dict] = []
        for k in range(len(items)):
            item = items[k]
            prev = out[-1] if out else None
            if k + 1 < len(items) and _left_number(items[k + 1], item):
                items[k + 1], item = item, items[k + 1]  # 번호보다 제목이 먼저 온 경우
            text = " ".join((item["block_content"] or "").split())
            once = item["block_label"] == "header" and seen[_norm(text)] == 1
            if prev and prev.get("_box") and item["block_label"] in ("header", "paragraph_title", "text", "doc_title"):
                a, b = prev["block_bbox"], item["block_bbox"]
                if _same_row(a, b) and b[0] >= a[2] - 5 and len(text) <= 60:
                    prev["block_content"] = join_box_title(prev["block_content"], text)
                    prev["block_bbox"] = [a[0], min(a[1], b[1]), b[2], max(a[3], b[3])]
                    prev["_box"] = False
                    continue
            if (once or item["block_label"] in ("paragraph_title", "text")) and is_box_number(text):
                item = {**item, "block_label": "paragraph_title", "block_content": text, "_box": True}
            elif once and looks_like_heading(text, 60) and (m := marker(text)) and (m[1] <= 50 or m[0] == "숫자.1" and re.search(r"[가-힣]{2}", text)):
                item = {**item, "block_label": "paragraph_title"}
            elif item["block_label"] in ("figure_title", "text") and not any(b["block_label"] not in _SKIP for b in out) and _PAGE_TITLE.match(text) and _table_follows(items[k + 1 :]):
                item = {**item, "block_label": "paragraph_title"}  # 쪽 맨 위의 "[통계표]", "2. 물가지수 추이 (5-1)"
            out.append(item)
        res["parsing_res_list"] = out


def _norm(s: str) -> str:
    return re.sub(r"[\W_]+", "", s).lower()


def apply_bookmarks(blocks: list[Block], marks: list[tuple[str, int, int | None]]) -> None:
    for title, level, page in marks:
        t = _norm(title)
        if not t:
            continue
        for b in blocks:
            if b.kind not in ("heading", "text") or b.level is not None or (page is not None and b.page != page + 1):
                continue
            s = _norm(b.text)
            if len(s) <= len(t) * 1.3 + 2 and (s == t or SequenceMatcher(None, s, t).ratio() >= 0.85):
                b.kind, b.level = "heading", level
                break


def _join_lines(text: str) -> str:
    """줄바꿈으로 끊긴 문단을 잇는다. 번호로 시작하는 줄은 남긴다."""
    out = ""
    for line in (ln.strip() for ln in text.split("\n")):
        if not line:
            continue
        new_item = re.match(r"(?:[-•·○□▪※]|[①-⑳]|\(?\d{1,2}[.)]|[가-하][.)])\s", line)
        out += ("\n" if new_item else " ") + line if out else line
    return out


def _fix_ocr_spacing(text: str) -> str:
    """한국어 OCR 이 빠뜨리는 문장 부호 뒤의 띄어쓰기를 채운다."""
    text = re.sub(r"(?<=[가-힣)][.,?!])(?=[가-힣])", " ", text)
    return re.sub(r"(?m)^(\s*\d{1,2}[.)])(?=[가-힣])", r"\1 ", text)


def _join_split_tables(blocks: list[Block]) -> list[Block]:
    """쪽이 바뀌며 끊긴 표를 잇는다. 사이에 다른 글이 없고 열 수가 같을 때만 잇는다."""
    out: list[Block] = []
    for b in blocks:
        p = out[-1] if out else None
        if (
            p and p.rows and b.rows and p.page_end is not None and b.page == p.page_end + 1
            and len(p.rows[0]) == len(b.rows[0])
        ):
            head = p.rows[: p.header_rows]
            same = [[_norm(c) for c in r] for r in b.rows[: p.header_rows]] == [[_norm(c) for c in r] for r in head]
            p.rows, p.page_end = p.rows + (b.rows[p.header_rows :] if same else b.rows), b.page_end
        else:
            out.append(b)
    return out


_PICTURE = {"image", "chart", "header_image", "footer_image", "seal"}
_SURE = 0.8  # 그림 속의 글은 이보다 확실한 줄만 쓴다


def _clusters(members: list[int], boxes: list[list[float]]) -> list[list[int]]:
    """그림 속의 줄을 말풍선이나 상자마다 묶는다. 위아래로 붙어 있고 좌우가 겹치는 줄이 한 묶음이다."""
    groups: list[list[int]] = []
    for i in sorted(members, key=lambda i: boxes[i][1]):
        x0, y0, x1, y1 = boxes[i]
        for g in groups:
            a0, _, a1, b1 = boxes[g[-1]]
            if min(x1, a1) - max(x0, a0) > 0.5 * min(x1 - x0, a1 - a0) and y0 - b1 < 0.9 * min(y1 - y0, b1 - boxes[g[-1]][1]):
                g.append(i)
                break
        else:
            groups.append([i])
    row = 0.8 * median(boxes[i][3] - boxes[i][1] for i in members) if members else 1
    return sorted(groups, key=lambda g: (round(boxes[g[0]][1] / max(row, 1)), boxes[g[0]][0]))  # 같은 줄에 나란히 있으면 왼쪽부터


def _keep_picture_text(res: dict) -> int:
    """레이아웃 모델이 머리말이나 그림으로 본 곳의 글을 본문으로 바꾸고, 흐려서 쓰지 않은 줄 수를 돌려준다.

    화면 캡처 속의 작은 글자나 로고처럼 확실히 읽지 못한 줄은 빼고, 신뢰도를 따질 때도 세지 않는다.
    """
    ocr = res.get("overall_ocr_res") or {}
    texts = ocr.get("rec_texts") or []
    boxes = [[float(v) for v in b] for b in (ocr["rec_boxes"] if texts else [])]
    solid = [b["block_bbox"] for b in res["parsing_res_list"] if b["block_label"] not in _PICTURE]

    def inside(line, box) -> bool:
        return box[0] <= (line[0] + line[2]) / 2 <= box[2] and box[1] <= (line[1] + line[3]) / 2 <= box[3]

    keep = [i for i, t in enumerate(texts) if any(inside(boxes[i], f) for f in solid)
            or float(ocr["rec_scores"][i]) >= _SURE and re.search(r"[^\W\d_]{2}|\d{2}", t)]
    if texts:
        res["overall_ocr_res"] = {**ocr, **{k: [ocr[k][i] for i in keep] for k in ("rec_texts", "rec_scores", "rec_boxes", "rec_polys")
                                            if ocr.get(k) is not None and len(ocr[k]) == len(texts)}}
    line_height = median([boxes[i][3] - boxes[i][1] for i in keep]) if keep else 0
    out = []
    for b in res["parsing_res_list"]:
        box, label = b["block_bbox"], b["block_label"]
        if label in _PICTURE:
            for group in _clusters([i for i in keep if inside(boxes[i], box)], boxes):
                x0, y0, x1, y1 = zip(*(boxes[i] for i in group))
                out.append({**b, "block_label": "text", "block_content": "\n".join(texts[i] for i in group),
                            "block_bbox": [min(x0), min(y0), max(x1), max(y1)]})
            continue
        if label in ("header", "footer"):
            title = label == "header" and box[3] - box[1] > line_height * 1.3 and looks_like_heading(b["block_content"] or "", 60)
            b = {**b, "block_label": "paragraph_title" if title else "text"}
        if b["block_label"] == "paragraph_title":
            b = {**b, "block_content": re.sub(r"^[\s,.'`+]+", "", b["block_content"] or "")}
        if b["block_label"] == "table" or re.search(r"\w", b["block_content"] or ""):
            out.append(b)
    res["parsing_res_list"] = out
    return len(texts) - len(keep)


_NUMBERED = re.compile(r"\s*(\d{1,2})[.．]\s*(\S.{3,39})$")


def _split_sibling_titles(pages: list[dict]) -> None:
    """스캔의 글 덩어리에 묻힌 "5.寧越警察署管轄地域" 을 떼어 제목으로 만든다.

    레이아웃 모델이 다른 곳에서 제목으로 본 "3.江陵警察署管轄地域" 과 번호가 이어지고 낱말이 닮은 줄만 제목으로 본다.
    """
    known: dict[int, tuple[str, float]] = {}
    for res in pages:
        for b in res["parsing_res_list"]:
            if b["block_label"] == "paragraph_title" and (m := _NUMBERED.match(b["block_content"] or "")):
                known.setdefault(int(m.group(1)), (_norm(m.group(2)), b["block_bbox"][3] - b["block_bbox"][1]))

    def sibling(line: str) -> float | None:
        m = _NUMBERED.match(line)
        if not m or not looks_like_heading(line, 45):
            return None
        for step in (1, 2, -1, -2):
            title, height = known.get(int(m.group(1)) - step, ("", 0.0))
            if title and SequenceMatcher(None, title, _norm(m.group(2)), autojunk=False).ratio() >= 0.6:
                return height
        return None

    found = True
    while found:  # 새로 찾은 제목을 발판으로 다음 번호를 찾는다
        found = False
        for res in pages:
            for b in res["parsing_res_list"]:
                for line in (b["block_content"] or "").split("\n") if b["block_label"] == "text" else []:
                    m = _NUMBERED.match(line)
                    if m and int(m.group(1)) not in known and (height := sibling(line)):
                        known[int(m.group(1))] = (_norm(m.group(2)), height)
                        found = True
    if not known:
        return
    for res in pages:
        out = []
        for b in res["parsing_res_list"]:
            part: list[str] = []
            x0, y0, x1, _ = b["block_bbox"]
            for line in (b["block_content"] or "").split("\n") if b["block_label"] == "text" else []:
                if height := sibling(line):
                    if any(p.strip() for p in part):
                        out.append({**b, "block_content": "\n".join(part).strip()})
                    out.append({**b, "block_label": "paragraph_title", "block_content": line.strip(), "block_bbox": [x0, y0, x1, y0 + height]})
                    part = []
                else:
                    part.append(line)
            if b["block_label"] != "text" or not b["block_content"]:
                out.append(b)
            elif any(p.strip() for p in part):
                out.append({**b, "block_content": "\n".join(part).strip()})
        res["parsing_res_list"] = out


def from_paddle(pages: list[dict], source: str = "", pdf_text: PdfText | None = None) -> Document:
    """PP-StructureV3 결과의 json['res'] 목록을 공통 구조로 옮긴다."""
    pages = [dict(p) for p in pages]
    _unwrap_headers(pages)
    _split_sibling_titles([r for i, r in enumerate(pages)
                           if not usable_text_layer({**r, "page_index": i if r.get("page_index") is None else r["page_index"]}, pdf_text)])
    blocks: list[Block] = []
    for i, res in enumerate(pages):
        idx = res.get("page_index")
        idx = i if idx is None else idx
        page_text = pdf_text if usable_text_layer({**res, "page_index": idx}, pdf_text) else None
        for item in _tables_in_figures(res, idx, page_text) if page_text else res["parsing_res_list"]:
            label = item["block_label"]
            if label in _SKIP:
                continue
            kind = _KIND.get(label, "text")
            content = item.get("block_content") or ""
            if kind == "table" and "<t" in content:
                rows, n_head, _, _ = _table_rows(res, item, idx, page_text)
                blocks.append(Block("table", rows=rows, header_rows=n_head, page=idx + 1))
                continue
            kind = "text" if kind == "table" else kind
            box, exact = item["block_bbox"], ""
            glyph = None
            if page_text is not None and kind != "formula":
                exact = page_text.text(idx, box, res["width"], res["height"])
                if glyph := re.match(r"[\ue000-\uf8ff]\s*", exact):
                    # 한글 문서의 번호 상자 글꼴은 글자 정보가 없어 번호만 OCR 에서 가져온다.
                    number = re.match(r"\d{1,2}", content)
                    exact = (number.group() + " " if number else "") + exact[glyph.end():]
                content = exact or _fix_ocr_spacing(content)
            elif kind not in ("formula", "code"):
                content = _fix_ocr_spacing(content)
            if kind == "heading" and is_box_number(content) and page_text is not None:
                # 번호 상자만 잡히고 옆의 제목은 놓친 경우 같은 줄 오른쪽 글자를 직접 읽는다.
                right = page_text.text(idx, [box[2] + 3, box[1], res["width"], box[3]], res["width"], res["height"])
                if looks_like_heading(right, 60):
                    content = join_box_title(content, right)
            if kind == "heading" and (not re.search(r"[^\W\d_]", content) or re.match(r"\s*[*※⇨➡→]", content) or _reports_values(content)):
                kind = "text"
            if page_text is not None and kind == "text" and not exact and not re.search(r"[^\W_]{2}", content):
                continue  # 그림 속 무늬를 글자로 잘못 읽은 조각
            lines = [ln for ln in content.split("\n") if ln.strip()]
            if not lines:
                continue
            size = None
            if kind in ("title", "heading"):
                size = float(box[3] - box[1]) / len(lines)
            text = content if kind == "code" else _join_lines(content)
            if kind == "heading":
                text = re.sub(r"^제\s*(\d+)\s*(?=[편장절관조])", r"제\1", text)
                if not glyph:
                    text = re.sub(r"^(\d{1,2})\s+(?=[가-힣])", r"\1. ", text)  # 번호 상자: "1 추진 배경"
            blocks.append(Block(kind, text, page=idx + 1, font_size=size))
    blocks = _join_split_tables(blocks)
    # 쪽 경계에서 끊긴 문단을 잇는다.
    joined: list[Block] = []
    for b in blocks:
        p = joined[-1] if joined else None
        if (
            p and p.kind == b.kind == "text" and p.page_end is not None and b.page == p.page_end + 1
            and not re.search(r"[.!?。:)\]]\s*$", p.text) and not re.match(r"[\W\d]|[가-하][.)]|제\s*\d", b.text)
        ):
            p.text, p.page_end = f"{p.text} {b.text}", b.page
        else:
            joined.append(b)
    # 제목 상자가 여러 개 잡히면 첫 번째만 문서 제목으로 두고 나머지는 단계를 추론한다.
    titles = [b for b in joined if b.kind == "title"]
    for b in titles[1:]:
        b.kind = "heading"
    for b in titles[:1]:
        b.level = 0
    return Document(joined, source, "paddle")


class PaddleEngine:
    """mode: auto(의심 쪽만 PaddleOCR-VL), fast(PP-StructureV3 만), accurate(모든 쪽을 PaddleOCR-VL).

    vl_ 로 시작하는 옵션은 PaddleOCR-VL 에 전달한다. 예: vl_server_url, vl_allow_cpu, vl_version.
    """

    def __init__(self, lang: str = "korean", device: str | None = None, mode: str = "auto",
                 thresholds: Thresholds | None = None, detect_rotation: bool = False,
                 hanja: bool = True, **options: Any):
        if mode not in ("auto", "fast", "accurate"):
            raise ValueError(f"mode 는 auto, fast, accurate 중 하나여야 합니다: {mode}")
        vl = {k[3:]: options.pop(k) for k in list(options) if k in ("vl_server_url", "vl_backend", "vl_allow_cpu", "vl_version", "vl_device")}
        self.lang, self.device, self.mode, self.options = lang, device, mode, options
        self.thresholds = thresholds or Thresholds()
        self.hanja = hanja and lang in ("korean", "ko")  # 한자가 섞인 스캔은 한자 모델도 함께 쓴다
        self._recognizers: list[HanjaRecognizer] = []
        # 표와 줄의 방향 모델이 바로 선 것을 뒤집어 글자를 깨뜨리거나 행 순서를 거꾸로 놓는 일이 있어 끈다.
        # 바로 선 쪽 안에 돌아간 표나 줄이 많은 문서에서만 켠다. 쪽 전체의 방향은 이 값과 상관없이 본다.
        self.table_options = {
            "use_table_orientation_classify": detect_rotation,
            "use_wired_table_cells_trans_to_html": True,  # 선이 있는 표는 찾은 칸의 위치로 구조를 만든다
        }
        self.options.setdefault("use_textline_orientation", detect_rotation)
        self.vl = PaddleVLEngine(**vl)
        self._pipeline = None

    @property
    def pipeline(self):
        if self._pipeline is None:
            from paddleocr import PPStructureV3

            opts = {"use_doc_unwarping": False, "use_chart_recognition": False, "use_seal_recognition": False,
                    "use_formula_recognition": False,
                    **self.options}
            if self.device:
                opts["device"] = self.device
            if not any(k.startswith(("text_detection_model", "text_recognition_model")) for k in opts):
                det, rec = PPStructureV3._get_ocr_model_names(None, self.lang, opts.pop("ocr_version", None))
                if rec is None:
                    raise ValueError(f"PaddleOCR 이 지원하지 않는 언어입니다: {self.lang}")
                # 한국어 시험에서 server 검출 모델과 정확도가 같고 CPU 에서 2배 이상 빨랐다.
                opts["text_detection_model_name"] = det.replace("server", "mobile")
                opts["text_recognition_model_name"] = rec
            self._pipeline = PPStructureV3(**opts)
            self._share_ocr()
            if self.hanja:
                self._add_hanja()
        return self._pipeline

    def _add_hanja(self) -> None:
        """쪽의 인식 모델을 한글과 한자를 함께 읽는 것으로 바꾼다. 한자 모델은 한국어 모델과 같은 장치와 엔진을 쓴다."""
        outer = self._pipeline.paddlex_pipeline
        try:
            for page in outer._pipelines if getattr(outer, "_multi_device_inference", False) else [outer._pipeline]:
                shared = page.general_ocr_pipeline
                for ocr in getattr(shared, "_pipelines", None) or [getattr(shared, "_pipeline", shared)]:
                    ocr.text_rec_model = HanjaRecognizer(
                        ocr.text_rec_model,
                        lambda ocr=ocr: ocr.create_model({"model_name": HANJA_MODEL, "model_dir": None, "batch_size": 6}))
                    self._recognizers.append(ocr.text_rec_model)
        except AttributeError as e:  # PaddleX 내부 구조가 바뀌면 한국어 모델만으로 읽는다
            warnings.warn(f"한자 모델을 붙이지 못해 한국어 모델만 씁니다: {e}", stacklevel=2)

    def _share_ocr(self) -> None:
        """PaddleX 는 표 방향 모델을 끄면 표 안의 글을 나눠 읽을 OCR 을 만들지 않아 도중에 멈춘다. 쪽에서 쓰는 것을 같이 쓴다."""
        if self.table_options["use_table_orientation_classify"]:
            return
        try:
            def inner(p):
                return p._pipelines if getattr(p, "_multi_device_inference", False) else [p._pipeline]

            for page in inner(self._pipeline.paddlex_pipeline):
                for table in inner(page.table_recognition_pipeline):
                    if table.general_ocr_pipeline is None:
                        table.general_ocr_pipeline = page.general_ocr_pipeline
        except AttributeError:  # PaddleX 내부 구조가 바뀌면 멈추는 것보다 방향 모델을 켜는 편이 낫다
            self.table_options["use_table_orientation_classify"] = True

    def read_pages(self, path: str | Path) -> list[dict]:
        return [r.json["res"] for r in self.pipeline.predict(str(path), **self.table_options)]

    def _undo_wrong_rotation(self, pages: list[dict], path: Path, pdf: PdfText | None) -> None:
        """방향 분류 모델이 바로 선 쪽을 뒤집는 일이 있어, 돌려서 읽은 쪽은 돌리지 않은 결과와 비교한다."""
        for i, res in enumerate(pages):
            if (res.get("doc_preprocessor_res") or {}).get("angle") not in (90, 180, 270):
                continue
            page = i if res.get("page_index") is None else res["page_index"]
            source = pdf.image(page, max(1, round(pdf.pdf[page].get_width() * 2))) if pdf else str(path)
            upright = [r.json["res"] for r in self.pipeline.predict(
                source, use_doc_orientation_classify=False, **self.table_options)][0]
            upright["page_index"] = page
            if (pdf and pdf.has_text(page)) or confidence(upright) > confidence(res):
                pages[i] = upright

    def _split_framed(self, pages: list[dict], path: Path, pdf: PdfText | None) -> None:
        """쪽을 통째로 표 하나로 보았거나 글을 많이 놓친 스캔에 테두리와 단 줄이 있으면 구역마다 다시 읽는다."""
        for i, res in enumerate(pages):
            page = i if res.get("page_index") is None else res["page_index"]
            res["page_index"] = page
            turned = (res.get("doc_preprocessor_res") or {}).get("angle") in (90, 180, 270)
            if turned or usable_text_layer(res, pdf):
                continue
            size = res["width"] * res["height"]
            huge = any(b["block_label"] == "table" and (b["block_bbox"][2] - b["block_bbox"][0]) * (b["block_bbox"][3] - b["block_bbox"][1]) > 0.5 * size
                       for b in res["parsing_res_list"])
            if not huge and dropped_ocr(res) < self.thresholds.max_dropped_ocr:
                continue
            if pdf:
                image = pdf.image(page, max(res["width"], 1600))
            else:
                import cv2

                image = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                continue
            image = image[..., :3].copy() if image.ndim == 3 else np.stack([image] * 3, -1)
            vertical, horizontal, mask = rules(image)
            regions = split_page(vertical, horizontal, image.shape[1], image.shape[0])
            if not regions:
                continue
            image[mask > 0] = 255
            pad, scale, parts = 24, image.shape[1] / res["width"], []
            for x0, y0, x1, y1 in regions:
                crop = np.pad(image[y0:y1, x0:x1], ((pad, pad), (pad, pad), (0, 0)), constant_values=255)
                read = [r.json["res"] for r in self.pipeline.predict(crop, use_doc_orientation_classify=False, **self.table_options)]
                parts.append((read[0], (x0 - pad) / scale, (y0 - pad) / scale))
            new = join_regions(res, parts, scale)
            if len(result_text(new)) >= 0.8 * len(result_text(res)):
                pages[i] = new

    @staticmethod
    def _rescue(pages: list[dict], pdf: PdfText | None) -> None:
        for res in pages:
            if not usable_text_layer(res, pdf):
                res["parsing_res_list"] = _rescue_scan(res)

    def parse(self, path: str | Path) -> Document:
        if self.mode == "accurate":
            return self.vl.parse(path)
        path = Path(path)
        pdf = PdfText(path) if path.suffix.lower() == ".pdf" else None
        try:
            started = time.monotonic()
            self.pipeline
            for r in self._recognizers:  # 모든 쪽에 글자가 들어 있는 PDF 는 OCR 글자를 쓰지 않으므로 한 번만 읽는다
                r.enabled = pdf is None or not all(pdf.has_text(i) for i in range(len(pdf.pdf)))
            pages = self.read_pages(path)
            self._undo_wrong_rotation(pages, path, pdf)
            self._split_framed(pages, path, pdf)
            self._rescue(pages, pdf)
            average = (time.monotonic() - started) / max(len(pages), 1)
            infos = self._route(pages, path, pdf)
            for info in infos:
                info.seconds = round(info.seconds + average, 2)
            # 쪽을 바꿔 넣은 뒤에 한꺼번에 옮겨야 쪽을 넘는 표, 문단, 제목 단계가 이어진다.
            doc = from_paddle(pages, str(path), pdf)
            doc.pages = infos
            if n := sum(i.needs_review for i in infos):
                doc.warnings.append(f"{len(infos)}쪽 중 {n}쪽은 인식 결과를 확인해야 합니다")
            if pdf:
                apply_bookmarks(doc.blocks, pdf.bookmarks())
            return doc
        finally:
            if pdf:
                pdf.close()

    def parse_picture(self, path: str | Path) -> Document:
        """슬라이드 그림처럼 한 장이 통째로 본문인 이미지. 바로 서 있다고 보고, 머리말 자리와 그림 속의 글도 읽는다."""
        if self.mode == "accurate":
            return self.vl.parse(path)
        started = time.monotonic()
        self.pipeline
        for r in self._recognizers:
            r.enabled = True
        pages = [r.json["res"] for r in self.pipeline.predict(str(path), use_doc_orientation_classify=False, **self.table_options)]
        unsure = 0
        for i, res in enumerate(pages):
            res["page_index"] = i
            unsure += _keep_picture_text(res)
        self._rescue(pages, None)
        spent = time.monotonic() - started
        infos = self._route(pages, Path(path), None)
        for info in infos:
            info.seconds = round(info.seconds + spent, 2)
            if unsure:
                info.note = "; ".join(filter(None, (info.note, f"그림 속의 흐린 글 {unsure}줄은 쓰지 않음")))
        doc = from_paddle(pages, str(path))
        doc.pages = infos
        return doc

    def _route(self, pages: list[dict], path: Path, pdf: PdfText | None) -> list[PageInfo]:
        """의심스러운 쪽을 PaddleOCR-VL 결과로 바꿔 넣고(pages 를 직접 고친다) 쪽별 기록을 돌려준다."""
        infos = []
        blocked = "빠르게 모드라 다시 읽지 않음" if self.mode == "fast" else self.vl.unavailable_reason()
        for i, res in enumerate(pages):
            if res.get("page_index") is None:
                res["page_index"] = i
            reasons, signals = check_page(res, pdf, self.thresholds)
            total, mixed, verified = mixed_rows(res, pdf)
            if verified:
                # 숫자를 PDF 글자와 줄마다 맞춰 보았으므로 칸 위치가 어긋났다는 의심은 거둔다.
                reasons[:] = [r for r in reasons if not r.startswith("표 ")]
            if mixed:
                reasons.append(f"표의 숫자 줄 {total}개 중 {mixed}개가 흩어지거나 다른 줄과 섞임")
            info = PageInfo(res["page_index"] + 1, "pp-structurev3", reasons, signals=signals)
            infos.append(info)
            if not reasons:
                continue
            if blocked:
                info.needs_review, info.note = True, blocked
                continue
            if self.hanja and not usable_text_layer(res, pdf) and _mixed_script(res):
                info.needs_review, info.note = True, "한글과 한자가 섞인 스캔은 PaddleOCR-VL 보다 지금 결과가 나아 다시 읽지 않음"
                continue
            started = time.monotonic()
            try:
                source = pdf.image(res["page_index"], res["width"]) if pdf else path
                new = self.vl.read_pages(source)[0]
            except Exception as e:  # 한 쪽이 실패해도 문서 전체를 잃지 않고 빠른 결과를 남긴다
                info.needs_review = True
                info.note = f"PaddleOCR-VL 실패: {type(e).__name__}: {str(e)[:200]}"
                if self.vl._pipeline is None or self.vl.server_url:
                    blocked = info.note  # 모델이나 서버 문제면 남은 쪽도 마찬가지다
                continue
            finally:
                info.seconds = time.monotonic() - started
            new = {**new, "page_index": res["page_index"]}
            accepted, problem = check_replacement(res, new, pdf)
            if accepted:
                pages[i], info.engine = new, "paddle-vl"
            info.needs_review, info.note = problem is not None, problem or ""
        return infos
