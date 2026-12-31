"""제목 단계 추론.

레이아웃 파서는 "이 줄은 제목"까지만 알려 주고 몇 단계 제목인지는 알려 주지 않는 경우가
많다. 여기서 한국어 번호 체계(제1장, 제1조, Ⅰ., 1., 가., 1), ① ...)와 글자 크기로 단계를 정한다.
"""
from __future__ import annotations

import re
from statistics import median

from .model import Block

_N = r"[0-9０-９一二三四五六七八九十百]+"
_ROMAN_ASCII = r"(?=[IVX])(?:X{0,3})(?:IX|IV|V?I{0,3})"

# (이름, 순위, 정규식). 순위가 작을수록 상위 제목이다.
FAMILIES: list[tuple[str, float, re.Pattern[str]]] = [
    (name, rank, re.compile(rx))
    for name, rank, rx in [
        ("고시", 8, r"[①-⑳○◎●]?\s*[가-힣\u4e00-\u9fff]{0,12}\s*(?:고시|공고|훈령|예규|告示|公告|訓令|例規)\s*[제第]\s*[\d,\-]+\s*[호號]\s*$"),
        ("부칙", 5, r"(?:부\s*칙|별\s*표|별\s*지|부\s*록|붙\s*임|참\s*고(?=\s*\d)|Appendix\b|APPENDIX\b|Annex\b)(?=$|[\s\d\[(<:.])"),
        ("편", 10, rf"[제第]\s*{_N}\s*[편編]|(?:Part|PART)\s+[\dIVX]+"),
        ("부", 12, rf"[제第]\s*{_N}\s*[부部](?=\s|$)"),
        ("장", 20, rf"[제第]\s*{_N}\s*[장章]|(?:Chapter|CHAPTER)\s+[\dIVX]+"),
        ("절", 30, rf"[제第]\s*{_N}\s*[절節节]|(?:Section|SECTION)\s+\d+"),
        ("관", 35, rf"[제第]\s*{_N}\s*[관款](?=\s|$)"),
        ("조", 40, rf"[제第]\s*{_N}\s*[조条條](?:의\s*\d+)?|(?:Article|ARTICLE)\s+\d+"),
        ("로마자", 50, rf"(?:[Ⅰ-Ⅻ]+\s*[.．]?|{_ROMAN_ASCII}[.．])(?=\s|[가-힣])"),
        ("전략", 55, r"[(\[<【]?\s*(?:전략|추진과제|과제|분야|부문|목표)\s*\d{1,2}(?=[)\]>】\s.:])"),
        ("숫자.", 60, r"\d{1,3}(?:[.\-]\d{1,3}){1,5}[.．]?(?=\s|[가-힣A-Za-z])|\d{1,3}[.．](?!\d)"),
        ("숫자상자", 62, r"\d{1,2}(?=\s?[가-힣])(?!\d*(?:개|년|월|일|인\s|차|단계|분기|명|건|억|만|천|회|세|층|호|위\s|주\s|시간|배|가지))"),
        ("□", 65, r"[□■◆◇▣◈]"),
        ("가.", 70, r"[가나다라마바사아자차카타파하][.．](?=\s|\S)"),
        ("A.", 72, r"[A-Z][.．](?=\s)"),
        ("○", 75, r"[○◯●ㅇ](?=\s)"),
        ("1)", 80, r"\d{1,3}\)"),
        ("a.", 82, r"[a-z][.．](?=\s)"),
        ("가)", 90, r"[가나다라마바사아자차카타파하]\)"),
        ("(1)", 100, r"[(（]\d{1,3}[)）]|[⑴-⒇]"),
        ("(가)", 110, r"[(（][가나다라마바사아자차카타파하][)）]|[㈎-㈛]"),
        ("①", 120, r"[①-⑳❶-❿➊-➓]"),
        ("㉮", 130, r"[㉮-㉻]"),
    ]
]
_UNNUMBERED = 140.0
_SENTENCE_END = re.compile(r"(?:[다요함됨음임]\s*[.。]|[。;,:：])\s*$|[a-z]{3,}\.\s*$")
_TOC_LINE = re.compile(r"(?:[.·…‥]\s*){3,}\s*\d*\s*$|\t\s*\d+\s*$")

_DATE_LINE = re.compile(r"^[\[(<]?\s*['‘’]?\d{2,4}\s*[.년/-]\s*\d{1,2}\s*[.월/-]?[\d\s.일()월화수목금토~,:-]*[\])>]?$")
_BODY_BULLET = re.compile(r"^\s*(?:[-–—*※·•ㆍ◦○◯●ㅇ▪☞→⇨⇒➡➜➔]|<|\d+\s*$)")
_BOX_NUMBER = re.compile(r"^([Ⅰ-Ⅻ]+|[IVX]+|\d{1,2}|(?:붙\s*임|참\s*고(?=\s*\d)|별\s*첨|부\s*록)\s*\d*)\s*[.．]?$")

# 문단 앞에 붙은 "제1조(목적) 이 규정은 ..." 을 제목과 본문으로 나눈다.
# 괄호 바로 뒤에 조사가 붙은 "제5조(휴가)에 따라" 는 본문 안의 참조이므로 건드리지 않는다.
_ARTICLE = re.compile(r"^(제\s*\d+\s*조(?:의\s*\d+)?\s*[(（\[【][^)）\]】]{1,60}[)）\]】])(?:\s+(.*))?$", re.S)
_CHAPTER_LINE = re.compile(rf"^(?:제\s*\d+\s*[편장절관](?:의\s*\d+)?|第\s*{_N}\s*[編章節款节])(?:\s+\S.*)?$")
_APPENDIX_LINE = re.compile(r"^부\s*칙(?:\s*[(（<〈\[].*)?$")


def marker(text: str) -> tuple[str, float] | None:
    """제목 앞 번호의 종류와 순위. 1.1 은 1. 보다 한 단계 아래로 친다."""
    s = text.strip()
    for name, rank, rx in FAMILIES:
        m = rx.match(s)
        if m:
            if name == "숫자.":
                depth = len(re.findall(r"\d+", m.group()))
                return f"숫자.{depth}", rank + 0.1 * (depth - 1)
            return name, rank
    return None


def looks_like_heading(text: str, max_chars: int = 80) -> bool:
    s = text.strip()
    return bool(re.search(r"[^\W\d_]", s)) and len(s) <= max_chars and "\n" not in s and not _SENTENCE_END.search(s) and not _TOC_LINE.search(s) and not _DATE_LINE.match(s)


def is_box_number(text: str) -> bool:
    return bool(_BOX_NUMBER.match(text.strip()))


def join_box_title(number: str, title: str) -> str:
    number = number.strip().rstrip(".．")
    return f"{number}{' ' if re.match('[가-힣]', number) else '. '}{title}"


def promote_boxed_titles(blocks: list[Block]) -> None:
    """[Ⅰ | 추진 배경] 처럼 한 줄짜리 표로 꾸민 장 제목을 제목으로 바꾼다. 관공서 문서에 많다."""
    for b in blocks:
        rows = [[c.strip() for c in r if c.strip()] for r in b.rows or []]
        rows = [r for r in rows if r]
        if len(rows) != 1 or len(rows[0]) != 2:
            continue
        m = _BOX_NUMBER.match(rows[0][0])
        title = " ".join(rows[0][1].split())
        if m and looks_like_heading(title, 60):
            b.kind, b.text, b.rows, b.level = "heading", join_box_title(m.group(1), title), None, None


def promote_strong_markers(blocks: list[Block]) -> list[Block]:
    """본문으로 분류된 '제N장', '제N조(…)' 문단을 제목으로 올린다."""
    out: list[Block] = []
    for b in blocks:
        s = b.text.strip()
        if b.kind in ("text", "list_item") and s and not _TOC_LINE.search(s):
            m = _ARTICLE.match(s)
            if m:
                out.append(Block("heading", m.group(1), page=b.page, font_size=b.font_size, bold=b.bold))
                if m.group(2):
                    out.append(Block("text", m.group(2).strip(), page=b.page, page_end=b.page_end, font_size=b.font_size))
                continue
            if looks_like_heading(s, 50) and (_CHAPTER_LINE.match(s) or _APPENDIX_LINE.match(s)):
                out.append(Block("heading", s, page=b.page, font_size=b.font_size, bold=b.bold))
                continue
        out.append(b)
    return out


def promote_by_style(blocks: list[Block]) -> None:
    """제목 스타일을 하나도 쓰지 않은 문서에서 굵거나 큰 짧은 문단을 제목으로 올린다."""
    if any(b.kind == "heading" and b.level is not None for b in blocks):
        return
    body: dict[float, int] = {}
    n_bold = n_all = 0
    for b in blocks:
        if b.kind == "text":
            n_all += len(b.text)
            n_bold += len(b.text) if b.bold else 0
            if b.font_size:
                body[b.font_size] = body.get(b.font_size, 0) + len(b.text)
    body_size = max(body, key=body.get) if body else None
    bold_is_special = n_bold < n_all * 0.7
    for b in blocks:
        if b.kind != "text" or not looks_like_heading(b.text, 60) or _BODY_BULLET.match(b.text):
            continue
        bigger = bool(body_size and b.font_size and b.font_size > body_size * 1.1)
        # "(전략4) ..." 처럼 번호가 붙은 전략, 과제 이름은 본문보다 조금만 커도 제목이다.
        named = (marker(b.text) or ("",))[0] == "전략" and bool(body_size and b.font_size and b.font_size > body_size)
        if bigger or named or (b.bold and bold_is_special):
            b.kind, b.level = "heading", None


_TOC_TITLE = re.compile(
    r"^[\W_]*(?:(?:표|그림|세부|전체|부록)?\s*목\s*차|차\s*례|순\s*서|目\s*[次录錄]|(?:table\s+of\s+)?contents)[\W_]*$", re.I
)
_LEADER = re.compile(r"[\s.·…‥ㆍ\-–]*\d*\s*$")


def is_toc_title(text: str) -> bool:
    return len(text) <= 40 and bool(_TOC_TITLE.match(text))


def _entry_key(line: str) -> str:
    """번호, 점선, 쪽수, 띄어쓰기를 뺀 제목. 목차 항목과 본문 제목을 맞춰 볼 때 쓴다."""
    s = _LEADER.sub("", line.strip()) if _TOC_LINE.search(line) else line
    return re.sub(r"[\W\d_Ⅰ-Ⅿ]+", "", s).lower()


def _lines(b: Block) -> list[str]:
    if b.rows:
        return [" ".join(dict.fromkeys(c.strip() for c in r if c.strip())) for r in b.rows]
    return b.text.splitlines()


def settle_toc(blocks: list[Block], lookahead: int = 3) -> set[int]:
    """목차 제목을 찾아 그 항목들이 본문의 제목 행세를 하지 않게 한다.

    목차 제목은 보통 본문 제목보다 글자가 커서, 그대로 두면 뒤의 본문 전체가 그 아래로 들어간다.
    돌려주는 id 의 제목은 assign_levels 가 하위 제목을 받지 않는 제목으로 다룬다.
    """
    keys = [[k for k in map(_entry_key, _lines(b)) if k] for b in blocks]
    last_seen: dict[str, int] = {k: i for i, ks in enumerate(keys) for k in ks}
    leaves: set[int] = set()
    done = -1
    for i, b in enumerate(blocks):
        if i <= done or b.rows or not is_toc_title(b.text):
            continue
        seen: list[str] = []
        end, entries, rows = i, 0, 0
        for j in range(i + 1, len(blocks)):
            c = blocks[j]
            if not _TOC_LINE.search(c.text) and any(k in seen and (k == seen[0] or last_seen[k] == j) for k in keys[j]):
                break  # 이미 나온 항목이 다시 나오면 본문이 시작된 것이다
            if not c.rows and any(len(ln) > 80 and not _TOC_LINE.search(ln) for ln in _lines(c)):
                break  # 긴 문단은 본문이다
            if keys[j]:
                lines = [ln for ln in _lines(c) if _entry_key(ln)]
                hits = sum(bool(_TOC_LINE.search(ln)) or last_seen[_entry_key(ln)] > j for ln in lines)
                if hits * 2 >= len(lines):
                    end, entries, rows = j, entries + hits, rows + 1
                    seen.extend(keys[j])
                elif j - end > lookahead:
                    break
            elif c.rows is None and c.text.strip().isdigit() and end == j - 1:
                end = j  # 쪽수만 따로 떨어진 줄
        # '순서' 나 'Contents' 는 다른 뜻으로도 쓰이므로 항목이 확인될 때만 목차로 본다.
        # 본문에 되풀이되는 소제목이 드문드문 걸린 것은 항목이 아니다.
        if entries < 2 or rows * 3 < 2 * sum(bool(k) for k in keys[i + 1 : end + 1]):
            end, entries = i, 0
        if not entries and not (re.search(r"목\s*차|차\s*례", b.text) and b.kind in ("title", "heading")):
            continue
        b.kind, b.level = "heading", None
        leaves.add(id(b))
        for c in blocks[i + 1 : end + 1]:
            if c.kind in ("title", "heading"):
                c.kind, c.level = "text", None
        done = end
    return leaves


def _keys(heads: list[Block], size_tolerance: float) -> list[float]:
    marks = [marker(h.text) for h in heads]
    if any(h.level is not None for h in heads):
        # 문서 스타일이 준 단계를 기준으로 삼고, 단계 없는 제목만 끼워 넣는다.
        known: dict[str, list[int]] = {}
        ranks: dict[str, float] = {}
        for h, m in zip(heads, marks):
            if h.level is not None and m:
                known.setdefault(m[0], []).append(h.level)
                ranks[m[0]] = m[1]
        fam = {k: median(v) for k, v in known.items()}
        deepest = max(h.level for h in heads if h.level is not None)
        keys = []
        for h, m in zip(heads, marks):
            if h.level is not None:
                keys.append(float(h.level))
            elif m and m[0] in fam:
                keys.append(float(fam[m[0]]))
            elif m:
                above = [fam[k] for k in fam if ranks[k] < m[1]]
                below = [fam[k] for k in fam if ranks[k] > m[1]]
                base = max(above) if above else (min(below) - 1 if below else deepest)
                keys.append(base + m[1] / 1000)
            else:
                keys.append(deepest + _UNNUMBERED / 1000)
        return keys

    sizes: dict[float, list[float]] = {}
    for h, m in zip(heads, marks):
        if m and h.font_size and m[1] >= 10:  # 부칙, 붙임은 글자 크기가 제각각이라 기준에서 뺀다
            sizes.setdefault(m[1], []).append(h.font_size)
    typical = sorted((rank, median(v)) for rank, v in sizes.items())
    clusters: list[float] = []
    for s in sorted({h.font_size for h, m in zip(heads, marks) if not m and h.font_size}, reverse=True):
        if not clusters or s < clusters[-1] * (1 - size_tolerance):
            clusters.append(s)

    notices = [h.font_size for h, m in zip(heads, marks) if m and m[0] == "고시" and h.font_size]
    keys = []
    for h, m in zip(heads, marks):
        if m:
            keys.append(m[1])
            continue
        if notices and h.font_size and h.font_size >= median(notices) * 1.5:
            keys.append(7.5)  # 관보의 "휘보" 처럼 고시 번호보다 훨씬 큰 제목은 새 난의 이름이다
            continue
        if not h.font_size:
            keys.append(_UNNUMBERED)
            continue
        idx = next(i for i, c in enumerate(clusters) if h.font_size >= c * (1 - size_tolerance))
        # 번호 있는 제목 중 크기가 가장 비슷한 것과 같은 단계로, 모두보다 크면 맨 위 바로 위 단계로 둔다.
        near = min(typical, key=lambda t: (round(abs(h.font_size - t[1]) / t[1], 2), t[0]), default=None)
        if near and abs(h.font_size - near[1]) <= near[1] * size_tolerance:
            keys.append(near[0])
            continue
        hit = next((t for t in typical if h.font_size > t[1]), None)
        if hit is None:
            keys.append((_UNNUMBERED if typical else 6.0) + idx / 100)
        else:
            keys.append(hit[0] - 0.05 - 0.001 * (len(clusters) - idx))
    return keys


def _number(text: str) -> list[str]:
    m = marker(text)
    return re.findall(r"\d+", re.match(r"[\d.\-]+", text.strip()).group()) if m and m[0].startswith("숫자.") else []


def assign_levels(blocks: list[Block], size_tolerance: float = 0.12) -> None:
    """모든 제목에 1부터 시작하는 빈틈없는 단계를 매긴다. title 은 0 이다."""
    toc = settle_toc(blocks)
    heads = [b for b in blocks if b.kind == "heading" and id(b) not in toc]
    first = next((b for b in blocks if b.text.strip() or b.rows), None)
    if (
        heads
        and first is heads[0]
        and first.level is None
        and not marker(first.text)
        and any(marker(h.text) for h in heads[1:])
        and not any(b.kind == "title" for b in blocks)
        and (not first.font_size or first.font_size >= max((h.font_size or 0) for h in heads))
    ):
        first.kind = "title"
        heads = heads[1:]
    keys = dict(zip(map(id, heads), _keys(heads, size_tolerance))) if heads else {}
    stack: list[float] = []
    numbers: list[list[str]] = []  # stack 에 있는 제목의 번호. "4-1." 이면 ["4", "1"]
    for b in blocks:
        if b.kind == "title":
            stack, numbers, b.level = [], [], 0
        elif id(b) in toc:
            stack, numbers, b.level = [], [], 1
        elif b.kind == "heading":
            key = keys[id(b)]
            number = _number(b.text)
            while stack and (
                stack[-1] >= key
                # "4-1." 은 "10." 의 하위 제목이 아니다. 통계표 부록처럼 번호가 처음부터 다시 시작한 것이다.
                or b.level is None and len(number) > 1 and numbers[-1] and numbers[-1][0] != number[0]
            ):
                stack.pop()
                numbers.pop()
            stack.append(key)
            numbers.append(number)
            b.level = len(stack)
