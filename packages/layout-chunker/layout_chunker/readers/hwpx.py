"""HWPX(OWPML) 읽기. 개요 단계, 자동 번호, 글자 크기, 병합 표, 글상자를 공통 구조로 옮긴다."""
from __future__ import annotations

import re
import zipfile
from collections import Counter
from pathlib import Path

from lxml import etree

from ..headings import looks_like_heading
from ..model import Block, Document, build_grid, grow_header, split_banners

_HANGUL = "가나다라마바사아자차카타파하"
_JAMO = "ㄱㄴㄷㄹㅁㅂㅅㅇㅈㅊㅋㅌㅍㅎ"


def _name(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _kids(el, name: str):
    return [c for c in el if _name(c) == name]


def _first(el, name: str):
    return next((c for c in el.iter() if _name(c) == name), None)


def _roman(n: int) -> str:
    out = ""
    for v, s in ((100, "C"), (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= v:
            out, n = out + s, n - v
    return out


def _format(n: int, fmt: str) -> str:
    def pick(chars: str) -> str:
        return chars[(n - 1) % len(chars)]

    return {
        "CIRCLED_DIGIT": lambda: chr(0x2460 + n - 1) if n <= 20 else str(n),
        "ROMAN_CAPITAL": lambda: _roman(n),
        "ROMAN_SMALL": lambda: _roman(n).lower(),
        "LATIN_CAPITAL": lambda: pick("ABCDEFGHIJKLMNOPQRSTUVWXYZ"),
        "LATIN_SMALL": lambda: pick("abcdefghijklmnopqrstuvwxyz"),
        "HANGUL_SYLLABLE": lambda: pick(_HANGUL),
        "CIRCLED_HANGUL_SYLLABLE": lambda: chr(0x326E + (n - 1) % 14),
        "HANGUL_JAMO": lambda: pick(_JAMO),
    }.get(fmt, lambda: str(n))()


class _Reader:
    def __init__(self, zf: zipfile.ZipFile):
        self.zf = zf
        self.char: dict[str, tuple[float, bool]] = {}
        self.para: dict[str, tuple[str, str, int]] = {}
        self.numbering: dict[str, dict[int, tuple[int, str, str]]] = {}
        self.counters: dict[str, list[int]] = {}
        self.outline_id = "1"
        self.deleting = 0  # 변경 추적으로 지운 구간의 깊이. 여러 문단에 걸칠 수 있다
        self.removed = 0
        self.unpaired: set = set()  # 끝 표시가 없는 삭제 시작
        self.deletions_declared = False
        header = next((n for n in zf.namelist() if n.lower().endswith("contents/header.xml")), None)
        if header:
            self._header(self._xml(header))

    def _xml(self, name: str):
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
        return etree.fromstring(self.zf.read(name), parser)

    def _header(self, root) -> None:
        for el in root.iter():
            n = _name(el)
            if n == "trackChange" and el.get("type", "").lower() == "delete":
                self.deletions_declared = True
            elif n == "charPr":
                self.char[el.get("id")] = (int(el.get("height", "1000")) / 100, bool(_kids(el, "bold")))
            elif n == "paraPr":
                h = _first(el, "heading")
                if h is not None:
                    self.para[el.get("id")] = (h.get("type", "NONE"), h.get("idRef", "0"), int(h.get("level", "0")))
            elif n == "numbering":
                self.numbering[el.get("id")] = {
                    int(p.get("level", "1")): (int(p.get("start") or 1), p.get("numFormat", "DIGIT"), p.text or "")
                    for p in _kids(el, "paraHead")
                }

    # -- 번호 ---------------------------------------------------------------
    def _number(self, num_id: str, level: int) -> str:
        """자동 번호는 글에 들어 있지 않아 직접 계산한다. level 은 0부터 시작한다."""
        heads = self.numbering.get(num_id)
        if not heads or level + 1 not in heads:
            return ""
        cnt = self.counters.setdefault(num_id, [0] * 10)
        cnt[level] = cnt[level] + 1 if cnt[level] else heads[level + 1][0] or 1
        for i in range(level + 1, len(cnt)):
            cnt[i] = 0

        def sub(m: re.Match[str]) -> str:
            lv = int(m.group(1))
            if lv not in heads:
                return ""
            return _format(max(cnt[lv - 1], 1), heads[lv][1])

        return re.sub(r"\^(\d+)", sub, heads[level + 1][2]).strip()

    # -- 문단 ---------------------------------------------------------------
    def section(self, name: str) -> list[Block]:
        root = self._xml(name)
        marks = [e for e in root.iter() if _name(e) in ("deleteBegin", "deleteEnd")]
        ends = {e.get("Id") for e in marks if _name(e) == "deleteEnd"}
        self.unpaired = {e for e in marks if _name(e) == "deleteBegin" and e.get("Id") not in ends}
        self.deleting = 0
        return [b for p in _kids(root, "p") for b in self.paragraph(p)]

    def _mark(self, el) -> bool:
        """변경 추적의 삭제 표시면 상태를 바꾸고 True."""
        n = _name(el)
        if n == "deleteBegin":
            self.deleting += 1
            self.removed += 1
        elif n == "deleteEnd":
            self.deleting = max(0, self.deleting - 1)
        else:
            return False
        return True

    def _t(self, t) -> str:
        out = [] if self.deleting else [t.text or ""]
        for c in t:
            if not self._mark(c) and not self.deleting:
                out.append({"tab": "\t", "lineBreak": "\n", "fwSpace": " ", "nbSpace": " ", "hyphen": "-"}.get(_name(c), ""))
            if not self.deleting:
                out.append(c.tail or "")
        return "".join(out)

    def paragraph(self, p) -> list[Block]:
        blocks: list[Block] = []
        notes: list[Block] = []
        text = ""
        sizes: Counter[tuple[float, bool]] = Counter()

        def flush() -> None:
            nonlocal text
            if text.strip():
                (size, bold), _ = sizes.most_common(1)[0]
                blocks.append(Block("text", text.strip(), font_size=size, bold=bold))
            text = ""
            sizes.clear()

        kind, ref, level = self.para.get(p.get("paraPrIDRef"), ("NONE", "0", 0))
        for run in _kids(p, "run"):
            style = self.char.get(run.get("charPrIDRef"), (10.0, False))
            for el in run:
                n = _name(el)
                if self._mark(el):
                    continue
                if n == "secPr":
                    self.outline_id = el.get("outlineShapeIDRef", self.outline_id)
                elif n == "t":
                    piece = self._t(el)
                    text += piece
                    sizes[style] += len(piece.strip()) or 0
                elif n == "ctrl" and any(self._mark(c) for c in el):
                    continue
                elif self.deleting:  # 지운 표, 글상자, 수식, 각주
                    continue
                elif n == "tbl":
                    flush()
                    blocks.extend(self.table(el))
                elif n == "equation":
                    script = _first(el, "script")
                    if script is not None and script.text:
                        text += f" {script.text.strip()} "
                        sizes[style] += 1
                elif n == "ctrl":
                    for c in el:
                        if _name(c) in ("footNote", "endNote"):
                            body = " ".join(b.text for b in self._sub(c) if b.text)
                            if body:
                                notes.append(Block("footnote", f"[주] {body}"))
                else:  # 글상자, 묶음 개체 등 안쪽의 글
                    inner = self._sub(el)
                    if inner:
                        flush()
                        blocks.extend(inner)
        flush()
        if self.unpaired and self.deleting:
            # 끝 표시가 없으면 그 문단까지만 지운 것으로 본다. 뒤의 본문 전체를 잃지 않기 위해서다.
            self.deleting -= min(self.deleting, sum(e in self.unpaired for e in p.iter()))
        first = next((b for b in blocks if b.kind == "text"), None)
        if kind in ("OUTLINE", "NUMBER") and first is not None:
            num = self._number(self.outline_id if kind == "OUTLINE" and ref == "0" else ref, level)
            if num:
                first.text = f"{num} {first.text}"
            # 개요 번호를 본문 문장에 쓰는 문서가 많아 짧고 문장이 아닌 것만 제목으로 본다.
            if kind == "OUTLINE" and looks_like_heading(first.text):
                first.kind, first.level = "heading", level + 1
            else:
                first.kind = "list_item"
        elif kind == "BULLET" and first is not None:
            first.kind, first.text = "list_item", f"- {first.text}"
        return blocks + notes

    def _sub(self, el) -> list[Block]:
        """el 안의 가장 가까운 문단들. 칸, 글상자, 각주의 삭제 구간은 바깥 글과 따로 센다."""
        outer, self.deleting = self.deleting, 0
        try:
            return self._nearest(el)
        finally:
            self.deleting = outer

    def _nearest(self, el) -> list[Block]:
        out: list[Block] = []
        for c in el:
            n = _name(c)
            if n == "p":
                out.extend(self.paragraph(c))
            elif n == "tbl":
                out.extend(self.table(c))
            elif n not in ("shapeComment", "caption", "script"):
                out.extend(self._nearest(c))
            elif n == "caption":
                out.extend(Block("caption", b.text) for b in self._sub(c) if b.text)
        return out

    # -- 표 -----------------------------------------------------------------
    def table(self, tbl) -> list[Block]:
        captions = [Block("caption", b.text) for c in _kids(tbl, "caption") for b in self._sub(c) if b.text]
        cells, inner, header_flags = [], [], {}
        for r, tr in enumerate(_kids(tbl, "tr")):
            for c, tc in enumerate(_kids(tr, "tc")):
                addr, span = next(iter(_kids(tc, "cellAddr")), None), next(iter(_kids(tc, "cellSpan")), None)
                row = int(addr.get("rowAddr", r)) if addr is not None else r
                col = int(addr.get("colAddr", c)) if addr is not None else c
                rs = max(1, int(span.get("rowSpan", 1))) if span is not None else 1
                cs = max(1, int(span.get("colSpan", 1))) if span is not None else 1
                content = self._sub(tc)
                inner.append(content)
                header_flags.setdefault(row, []).append(tc.get("header") == "1")
                cells.append((row, col, rs, cs, " ".join(_flat(content).split())))
        if len([c for c in cells if c[4]]) <= 1 or all(c[1] == 0 for c in cells):
            # 칸 하나짜리 표는 제목 상자나 테두리로 쓰인 것이므로 글로 푼다.
            return captions + [b for content in inner for b in content]
        n_head = 0
        while header_flags.get(n_head) and all(header_flags[n_head]):
            n_head += 1
        n_head = n_head or max((c[2] for c in cells if c[0] == 0), default=1)
        banners, cells = split_banners(cells)
        captions += [Block("caption", t) for t in banners]
        n_head = grow_header(cells, max(n_head - len(banners), 1))
        rows = build_grid(cells, n_head)
        return captions + [Block("table", rows=rows, header_rows=n_head)]


def _flat(blocks: list[Block]) -> str:
    parts = []
    for b in blocks:
        parts.append(" / ".join(" ".join(c for c in r if c) for r in b.rows) if b.rows else b.text)
    return "\n".join(p for p in parts if p)


def read_hwpx(path: str | Path) -> Document:
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        if any(n.endswith("manifest.xml") and b"encryption-data" in zf.read(n) for n in names):
            raise ValueError(f"암호가 걸린 HWPX 입니다: {path}")
        sections = sorted(
            (n for n in names if re.search(r"contents/section\d+\.xml$", n, re.I)),
            key=lambda n: int(re.findall(r"\d+", n)[-1]),
        )
        if not sections:
            raise ValueError(f"HWPX 본문을 찾지 못했습니다: {path}")
        reader = _Reader(zf)
        blocks = [b for n in sections for b in reader.section(n)]
    doc = Document(blocks, str(path), "hwpx")
    if reader.removed:
        doc.warnings.append(f"변경 추적으로 삭제된 내용 {reader.removed}곳을 뺐습니다")
    elif reader.deletions_declared:
        doc.warnings.append("변경 추적 기록에 삭제가 있으나 본문에 표시가 없습니다. 지운 글이 남아 있을 수 있으니 원본을 확인하세요")
    return doc
