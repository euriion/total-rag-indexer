"""글자가 들어 있는 PDF 의 숫자 표를 글자 위치로 검사하고, 행이 섞였으면 다시 만든다.

표 모델은 선이 없거나 행이 촘촘한 통계표에서 몇 행을 한 칸으로 묶거나 옆 행의 숫자를 섞는 일이
많다. PDF 안의 글자 위치는 정확하므로, 숫자가 늘어선 줄은 그 줄 그대로 한 행이어야 한다.
"""
from __future__ import annotations

import re
from collections import Counter
from statistics import median

Word = tuple[str, float, float, float, float]  # 글자, 왼쪽, 위, 오른쪽, 아래 (이미지 좌표)

_VALUE = r"[-–−+△▲▽▼]?\s?\d[\d,]*(?:\.\d+)?(?:%p?|p|원)?"
_NUMBER = re.compile(rf"^(?:{_VALUE}|\({_VALUE}\)|\[{_VALUE}\]|[-–−])$")
_DATE = re.compile(r"^(?:19|20)\d\d\.\s*\d{1,2}\.\s*\d{1,2}\.?$")
_DIGIT = re.compile(r"\d")
MIN_NUMBERS = 3  # 한 줄에 숫자가 이만큼 있으면 숫자 행으로 본다


def _key(s: str) -> str:
    return re.sub(r"\s", "", s)


def is_number(word: str) -> bool:
    return bool(_NUMBER.match(word) or _DATE.match(word))


def lines_in(words: list[Word], box) -> list[list[Word]]:
    """표 영역의 낱말을 같은 높이끼리 묶는다."""
    inside = [w for w in words if box[0] <= (w[1] + w[3]) / 2 <= box[2] and box[1] <= (w[2] + w[4]) / 2 <= box[3]]
    if not inside:
        return []
    tol = median(w[4] - w[2] for w in inside) * 0.35
    lines: list[list[Word]] = []
    for w in sorted(inside, key=lambda w: w[2] + w[4]):
        cy = (w[2] + w[4]) / 2
        if lines and abs(cy - median((v[2] + v[4]) / 2 for v in lines[-1])) <= tol:
            lines[-1].append(w)
        else:
            lines.append([w])
    return [sorted(ln, key=lambda w: w[1]) for ln in lines]


def number_lines(lines: list[list[Word]], share: float = 0.5) -> list[int]:
    """숫자가 3개 이상이고 낱말의 share 이상인 줄. 스캔은 이름 글자가 하나씩 떨어져 읽히므로 share 를 낮춰서 쓴다."""
    return [
        i for i, ln in enumerate(lines)
        if (n := sum(is_number(w[0]) for w in ln)) >= MIN_NUMBERS and n >= len(ln) * share
    ]


def row_problems(lines: list[list[Word]], rows: list[list[str]], share: float = 0.5) -> tuple[int, int]:
    """(숫자 줄의 수, 그중 결과에서 흩어지거나 다른 줄과 섞인 줄의 수)"""
    total, broken, _ = _match_rows(lines, rows, share)
    return total, len(broken)


def _match_rows(lines: list[list[Word]], rows: list[list[str]], share: float = 0.5) -> tuple[int, set[int], dict[int, list[int]]]:
    """(숫자 줄의 수, 문제 있는 줄, 두 줄 이상이 합쳐진 행 -> 그 줄들)"""
    numeric = number_lines(lines, share)
    if not numeric:
        return 0, set(), {}
    grid = [_key("".join(r)) for r in rows]
    counts = [Counter(_key(c) for cell in r for c in cell.split()) for r in rows]
    home: dict[int, list[int]] = {}
    broken: set[int] = set()
    left = min(lines[i][0][1] for i in numeric)
    label_edge = left + 0.6 * median(ln[-1][3] - ln[0][1] for ln in (lines[i] for i in numeric)) / max(
        median(len(lines[i]) for i in numeric), 1)
    used: Counter = Counter()
    for i in numeric:
        want = Counter(_key(w[0]) for w in lines[i])
        total = sum(want.values())

        def hit(r: int) -> int:
            exact = sum((want & counts[r]).values())
            return exact if exact == total else sum(n for k, n in want.items() if counts[r][k] >= n or (len(k) > 3 and k in grid[r]))

        best = max(range(len(rows)), key=lambda r: (hit(r), -used[r]), default=None)
        if best is None or hit(best) < total * 0.9:
            broken.add(i)
        else:
            used[best] += 1
            home.setdefault(best, []).append(i)
    fused: dict[int, list[int]] = {}
    for row, members in home.items():
        # 한 행에 두 줄이 들어갔어도 둘째 줄에 자기 이름이 없으면 (괄호 값처럼) 원래 한 행일 수 있다.
        named = [i for i in members if lines[i][0][1] <= label_edge]
        if len(named) > 1:
            broken.update(named)
            fused[row] = members
    return len(numeric), broken, fused


def split_fused(lines: list[list[Word]], rows: list[list[str]], share: float = 0.5) -> list[list[str]] | None:
    """표의 열은 맞고 두 줄이 한 행으로 합쳐지기만 했으면 그 행만 줄마다 나눈다. 글이 남으면 None."""
    _, _, fused = _match_rows(lines, rows, share)
    if not fused:
        return None
    out: list[list[str]] = []
    for r, row in enumerate(rows):
        if r not in fused:
            out.append(row)
            continue
        left = [Counter(c.split()) for c in row]
        for i in fused[r]:
            made: list[list[str]] = [[] for _ in row]
            at = 0
            for w in lines[i]:
                k = next((k for k in range(at, len(row)) if left[k][w[0]] > 0), None)
                if k is None:
                    return None
                left[k][w[0]] -= 1
                made[k].append(w[0])
                at = k
            out.append([" ".join(c) for c in made])
        if any(sum(c.values()) for c in left):
            return None
    return out


def looks_like_table(lines: list[list[Word]], share: float = 0.5) -> bool:
    """그림이나 차트로 분류된 영역이 실제로는 숫자 표인가. 이름 붙은 숫자 줄이 같은 열로 늘어서 있어야 한다."""
    numeric = number_lines(lines, share)
    named = [i for i in numeric if not is_number(lines[i][0][0])]
    if len(named) < 2 or len(named) < len(numeric) * 0.8 or not (made := rebuild(lines, share=share)):
        return False
    body = [r for r in made[0][made[1]:] if sum(is_number(c) for c in r) >= MIN_NUMBERS]
    cells = [c for r in body for c in r[1:]]
    return len(body) >= 2 and sum(is_number(c) for c in cells) >= 0.8 * len(cells)


def _columns(body: list[list[Word]], letter: int = 2) -> list[tuple[float, float]]:
    """본문 줄의 글자가 한 번도 지나지 않는 세로 틈을 기준으로 열을 나눈다."""
    spans = sorted((w[1], w[3]) for ln in body for w in ln)
    out = [list(spans[0])]
    for a, b in spans[1:]:
        if a > out[-1][1] + 0.5:
            out.append([a, b])
        else:
            out[-1][1] = max(out[-1][1], b)
    # 글자 상자가 서로 닿을 만큼 촘촘한 열은 줄마다 놓인 숫자의 개수로 나눈다.
    cols: list[tuple[float, float]] = []
    for x0, x1 in out:
        per_line = [ws for ln in body if (ws := [w for w in ln if x0 <= (w[1] + w[3]) / 2 <= x1])]
        n, count = Counter(map(len, per_line)).most_common(1)[0]
        same = [ws for ws in per_line if len(ws) == n]
        if n < 2 or count < len(per_line) * 0.7 or not all(is_number(w[0]) for ws in same for w in ws[1:]):
            cols.append((x0, x1))
            continue
        cols.extend((median(ws[k][1] for ws in same), median(ws[k][3] for ws in same)) for k in range(n))
    # "전 국", "(청 주)" 처럼 칸 너비에 맞춰 벌린 이름이 여러 열로 갈라졌으면 다시 붙인다.
    joined: list[tuple[float, float]] = []
    spaced = False
    for x0, x1 in cols:
        inside = [w[0] for ln in body for w in ln if x0 <= (w[1] + w[3]) / 2 <= x1]
        letters = not any(is_number(t) for t in inside) and median(map(len, inside)) <= letter
        if letters and spaced:
            joined[-1] = (joined[-1][0], x1)
        else:
            joined.append((x0, x1))
        spaced = letters
    return joined


def rebuild(lines: list[list[Word]], cells: list = (), share: float = 0.5) -> tuple[list[list[str]], int] | None:
    """글자 위치만으로 (행 목록, 머리글 행 수) 를 만든다. 숫자 표로 보기 어려우면 None.

    cells 는 표 모델이 찾은 칸의 위치다. 머리글이 몇 열에 걸치는지 알아내는 데만 쓴다.
    """
    numeric = number_lines(lines, share)
    if len(numeric) < 2:
        return None
    # 머리글 안의 연도 줄(2023 2024 2025)은 본문 숫자 줄이 아니다.
    first = numeric[0]
    body = [lines[i] for i in numeric if i >= first]
    cols = _columns(body, 2 if share >= 0.5 else 1)
    if len(cols) < 3:
        return None
    edges = [(cols[i][1] + cols[i + 1][0]) / 2 for i in range(len(cols) - 1)]

    def col(x: float) -> int:
        return sum(x > e for e in edges)

    rows, n_head = [], 0
    for i, ln in enumerate(lines):
        row: list[list[str]] = [[] for _ in cols]
        if i < first:
            # 여러 열에 걸친 머리글은 걸친 열마다 적는다. 가까운 낱말은 한 머리글로 본다.
            groups: list[list[Word]] = []
            for w in ln:
                prev = groups[-1][-1] if groups else None
                # "24.12월" 과 "25.1월" 처럼 서로 다른 열에 놓인 날짜는 가까워도 다른 머리글이다.
                dates = prev and _DIGIT.search(prev[0]) and _DIGIT.search(w[0]) and col((prev[1] + prev[3]) / 2) != col((w[1] + w[3]) / 2)
                if prev and not dates and w[1] - prev[3] < (w[4] - w[2]) * 0.6:
                    groups[-1].append(w)
                else:
                    groups.append([w])
            for g in groups:
                a, b = g[0][1], g[-1][3]
                x, y = (a + b) / 2, (g[0][2] + g[0][4]) / 2
                around = [c for c in cells if c[0] <= x <= c[2] and c[1] <= y <= c[3]]
                if around:
                    cell = min(around, key=lambda c: (c[2] - c[0]) * (c[3] - c[1]))
                    a, b = min(a, cell[0]), max(b, cell[2])
                hit = [k for k, (x0, x1) in enumerate(cols) if a <= (x0 + x1) / 2 <= b or x0 <= a and b <= x1] or [col((a + b) / 2)]
                for k in hit:
                    row[k].append(" ".join(w[0] for w in g))
            n_head += 1
        else:
            for w in ln:
                row[col((w[1] + w[3]) / 2)].append(w[0])
        rows.append([" ".join(c) for c in row])
    return _attach_wrapped_names(rows, n_head), n_head


def _attach_wrapped_names(rows: list[list[str]], n_head: int) -> list[list[str]]:
    """이름이 두 줄이고 숫자가 그 가운데 높이에 있으면 이름만 있는 위아래 줄을 숫자 행에 붙인다."""
    def only_name(r: int) -> bool:
        return n_head <= r < len(rows) and bool(rows[r][0]) and not any(rows[r][1:])

    used: set[int] = set()
    for r in range(n_head, len(rows)):
        if not rows[r][0] and any(rows[r]) and only_name(r - 1) and only_name(r + 1) and r - 1 not in used:
            rows[r] = [f"{rows[r - 1][0]} {rows[r + 1][0]}", *rows[r][1:]]
            used |= {r - 1, r + 1}
    return [row for r, row in enumerate(rows) if r not in used]
