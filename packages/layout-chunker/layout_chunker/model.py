"""모든 파서가 공통으로 만들어 내는 문서 구조."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# title/heading 은 계층을 만들고, 나머지는 본문이 된다.
KINDS = {"title", "heading", "text", "list_item", "table", "code", "formula", "caption", "footnote"}


@dataclass
class Block:
    kind: str
    text: str = ""
    level: int | None = None  # 제목 깊이. None 이면 headings.assign_levels 가 추론한다
    page: int | None = None  # 1부터 시작
    page_end: int | None = None
    rows: list[list[str]] | None = None  # 표 전용
    header_rows: int = 1
    font_size: float | None = None
    bold: bool = False

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown block kind: {self.kind}")
        if self.page_end is None:
            self.page_end = self.page


@dataclass
class PageInfo:
    """쪽마다 어느 엔진이 읽었고 왜 그랬는지의 기록. 판정 기준을 맞출 때 쓴다."""

    page: int
    engine: str
    reasons: list[str] = field(default_factory=list)  # 빠른 결과를 의심한 이유
    needs_review: bool = False  # 사람이 확인하는 것이 좋은 쪽
    note: str = ""  # 다시 읽지 못했거나 결과를 쓰지 않은 이유
    seconds: float = 0.0  # 걸린 시간. PP-StructureV3 는 문서 전체를 쪽수로 나눈 평균, 다시 읽은 쪽은 그 시간을 더한다
    signals: dict[str, float] = field(default_factory=dict)


@dataclass
class Document:
    blocks: list[Block]
    source: str = ""
    parser: str = ""
    warnings: list[str] = field(default_factory=list)
    pages: list[PageInfo] = field(default_factory=list)  # pdf 와 이미지에만 있다


Cell = tuple[int, int, int, int, str]  # 행, 열, 행병합, 열병합, 글

_LONG = 40  # 세로로 병합된 칸의 글이 이보다 길면 행마다 되풀이하지 않는다


def split_banners(cells: list[Cell]) -> tuple[list[str], list[Cell]]:
    """표 맨 위에서 모든 열을 병합한 제목 줄을 떼어 낸다. (제목 글, 나머지 칸)"""
    banners: list[str] = []
    n_cols = max((c + cs for _, c, _, cs, _ in cells), default=0)
    while n_cols > 1:
        top = [x for x in cells if x[0] == 0]
        rest = [x for x in cells if x[0] > 0]
        texts = [x for x in top if x[4].strip()]
        # "(단위 : 건, 억원)" 은 표의 폭만큼 병합하지 않고 한 칸에만 적는 일이 많다.
        if not rest or len(texts) != 1 or texts[0][3] < n_cols and not _UNIT.match(texts[0][4]):
            break
        height = texts[0][2]
        banners.append(texts[0][4])
        cells = [(r - height, *x) for r, *x in rest if r >= height]
        if not cells:
            break
    return banners, cells


_UNIT = re.compile(r"\s*[(\[<〈※*]?\s*단\s*위\s*[:：]")
_DATA = re.compile(r"[-–−+△▲▽▼(]?\s?\d[\d,.]*\s*(?:%p?|원|명|개|건|권|점)?\)?|[-–−]")
_YEAR = re.compile(r"(?:19|20)\d\d")


def _is_data_row(cells: list[Cell], row: int) -> bool:
    """값(숫자나 -)이 절반 넘게 놓인 행. 연도만 늘어선 행은 머리글일 수 있다."""
    texts = [t.strip() for r, _, _, _, t in cells if r == row and t.strip()]
    values = [t for t in texts if _DATA.fullmatch(t) and not _YEAR.fullmatch(t)]
    return len(values) * 2 > len(texts)


def grow_header(cells: list[Cell], header_rows: int) -> int:
    """병합된 머리글이 아래 행까지 이어지면 그 행도 머리글로 본다. 예: "2024년" 아래의 "건수 | 금액" """
    n_rows = max((r + rs for r, _, rs, _, _ in cells), default=0)
    n = header_rows
    while n < min(n_rows - 1, 5):
        tall = max((r + rs for r, _, rs, _, t in cells if r < n and len(t) <= _LONG), default=n)
        if tall > n:
            # 왼쪽 이름 칸만 아래로 병합된 표에서는 그 옆이 자료 행이다.
            if _is_data_row(cells, n):
                break
            n = min(tall, n_rows - 1) if not any(_is_data_row(cells, r) for r in range(n, min(tall, n_rows - 1))) else n + 1
            continue
        wide = [(c, c + cs) for r, c, rs, cs, t in cells if r + rs == n and cs > 1 and t.strip()]
        below = [(c, cs, t.strip()) for r, c, _, cs, t in cells if r == n]
        sub = [t for c, cs, t in below if t and any(a <= c < b for a, b in wide)]
        # 이름 칸처럼 병합 밖에도 글이 있으면 하위 머리글이 아니라 본문 행이다.
        outside = any(t and not any(a <= c < b for a, b in wide) for c, _, t in below)
        if outside or len(sub) < 2 or len(set(sub)) < 2 or any(any(ch.isdigit() for ch in t) and not t[-1] in "년월일분기차" for t in sub):
            break
        n += 1
    return n


def build_grid(cells: list[Cell], header_rows: int = 1) -> list[list[str]]:
    """칸 목록을 사각형 표로 편다. 병합된 칸의 글은 필요한 곳에만 되풀이한다.

    세로 병합: 짧은 글은 아래 행에도 적어 행이 나뉘어도 뜻이 남게 하고, 긴 글은 첫 행에만 둔다.
    가로 병합: 아래에 하위 머리글이 있는 머리글만 열마다 적고, 나머지는 첫 칸에만 둔다.
    원래 같은 값이 나란히 있는 칸은 병합이 아니므로 그대로 둔다.
    """
    if not cells:
        return []
    n_rows = max(r + rs for r, _, rs, _, _ in cells)
    n_cols = max(c + cs for _, c, _, cs, _ in cells)
    grid = [[""] * n_cols for _ in range(n_rows)]
    for r, c, rs, cs, text in cells:
        for rr in range(r, r + rs):
            if rr > r and len(text) > _LONG:
                break
            for cc in range(c, c + cs):
                if cc == c or r + rs < header_rows:
                    grid[rr][cc] = text
    # 위에서 내려온 병합 글뿐인 행은 같은 내용의 되풀이다. 글이 하나도 없는 행도 뺀다.
    own = {r for r, _, _, _, t in cells if t.strip()}
    return [row for r, row in enumerate(grid) if r < header_rows or r in own]
