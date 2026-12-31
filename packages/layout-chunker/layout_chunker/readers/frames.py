"""관보처럼 테두리와 단 사이의 줄이 있는 스캔을 줄을 따라 나눈다.

레이아웃 모델은 이런 쪽을 통째로 표 하나로 보거나 일부를 놓친다. 줄로 나눈 구역을 따로 읽으면 단과 표가 제대로 나온다.
"""
from __future__ import annotations

from typing import Any

import numpy as np

Box = tuple[int, int, int, int]  # 왼쪽, 위, 오른쪽, 아래


def rules(image: np.ndarray) -> tuple[list[Box], list[Box], np.ndarray]:
    """(긴 세로줄, 긴 가로줄, 줄이 지나는 화소)"""
    import cv2

    gray = image if image.ndim == 2 else cv2.cvtColor(image[..., :3], cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    square = np.ones((3, 3), np.uint8)
    dark = cv2.dilate((gray < 128).astype(np.uint8), square)
    found: list[list[Box]] = []
    mask = np.zeros((h, w), np.uint8)
    for kernel in ((h // 12, 1), (1, w // 8)):
        n, labels, stats, _ = cv2.connectedComponentsWithStats(cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones(kernel, np.uint8)))
        kept = []
        for i in range(1, n):
            x, y, bw, bh = (int(v) for v in stats[i][:4])
            if min(bw, bh) <= 0.02 * w:  # 더 두꺼우면 줄이 아니라 검은 띠나 그림이다
                kept.append((x, y, x + bw, y + bh))
                part = labels[y : y + bh, x : x + bw] == i
                mask[y : y + bh, x : x + bw] |= part.astype(np.uint8)
        found.append(kept)
    return found[0], found[1], cv2.dilate(mask, square)


def split_page(vertical: list[Box], horizontal: list[Box], width: int, height: int) -> list[Box]:
    """테두리 안을 단 사이의 세로줄과 단을 가로지르는 가로줄로 나눈 구역을 읽는 순서로 돌려준다. 그런 쪽이 아니면 빈 목록."""
    sides = [v for v in vertical if v[3] - v[1] >= 0.5 * height and 0.02 * width < v[0] and v[2] < 0.98 * width]
    pairs = [(b[0] - a[2], a, b) for a in sides for b in sides if b[0] - a[2] >= 0.5 * width]
    if not pairs:
        return []
    _, a, b = max(pairs)
    left, right, top, bottom = a[2], b[0], min(a[1], b[1]), max(a[3], b[3])
    span = right - left
    inner = [v for v in vertical if left + 0.1 * span < v[0] and v[2] < right - 0.1 * span and v[3] > top and v[1] < bottom]
    across = [h for h in horizontal if min(h[2], right) - max(h[0], left) >= 0.85 * span and top + 0.03 * height < h[1] < bottom - 0.03 * height]
    if sum(v[3] - v[1] for v in inner) < 0.3 * (bottom - top) or len(across) > 4:
        return []  # 단이 없거나 가로줄이 많은 진짜 표
    gap = 0.03 * height
    cuts = [top]
    for y in sorted(y for v in [*inner, *across] for y in {v[1], v[3]}):
        if y - cuts[-1] > gap and bottom - y > gap:
            cuts.append(y)
    cuts.append(bottom)
    bands: list[tuple[int, int, list[int]]] = []
    for y0, y1 in zip(cuts, cuts[1:]):
        xs = sorted((v[0] + v[2]) // 2 for v in inner if min(v[3], y1) - max(v[1], y0) > 0.7 * (y1 - y0))
        if len(xs) > 2:
            return []  # 세로줄이 많으면 선이 있는 표다
        same = bands and not any(abs(h[1] - y0) <= gap for h in across) and len(bands[-1][2]) == len(xs)
        if same and all(abs(p - q) < 0.02 * width for p, q in zip(bands[-1][2], xs)):
            bands[-1] = (bands[-1][0], y1, xs)
        else:
            bands.append((y0, y1, xs))
    out: list[Box] = []
    for y0, y1, xs in bands:
        for x0, x1 in zip([left, *xs], [*xs, right]):
            lines = sorted(h[1] for h in horizontal if min(h[2], x1) - max(h[0], x0) >= 0.85 * (x1 - x0) and y0 + gap < h[1] < y1 - gap)
            for p, q in zip([y0, *lines], [*lines, y1]):
                out.append((x0, p, x1, q))
    return out


def _moved(box, x: float, y: float, scale: float) -> list[float]:
    return [float(box[0]) / scale + x, float(box[1]) / scale + y, float(box[2]) / scale + x, float(box[3]) / scale + y]


def join_regions(page: dict, parts: list[tuple[dict, float, float]], scale: float) -> dict:
    """구역마다 읽은 결과를 쪽 좌표로 옮겨 한 쪽의 결과로 합친다. parts 는 (결과, 구역의 왼쪽, 위)."""
    blocks: list[dict] = []
    tables: list[dict] = []
    ocr: dict[str, list[Any]] = {"rec_texts": [], "rec_scores": [], "rec_boxes": [], "rec_polys": []}
    for res, x, y in parts:
        blocks += [{**b, "block_bbox": _moved(b["block_bbox"], x, y, scale)} for b in res["parsing_res_list"]]
        tables += [{**t, "cell_box_list": [_moved(c, x, y, scale) for c in t["cell_box_list"]]} for t in res.get("table_res_list") or []]
        read = res.get("overall_ocr_res") or {}
        if read.get("rec_texts"):
            ocr["rec_texts"] += list(read["rec_texts"])
            ocr["rec_scores"] += [float(s) for s in read["rec_scores"]]
            ocr["rec_boxes"] += [_moved(b, x, y, scale) for b in read["rec_boxes"]]
            ocr["rec_polys"] += [[[float(px) / scale + x, float(py) / scale + y] for px, py in p] for p in read["rec_polys"]]
    return {**page, "parsing_res_list": blocks, "table_res_list": tables, "overall_ocr_res": ocr}
