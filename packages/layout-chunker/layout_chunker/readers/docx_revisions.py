"""변경 추적이 남은 docx 를 '모두 적용'한 모습으로 바꾼다.

Docling 은 지운 글은 빼지만 옮긴 글(w:moveTo)까지 빠뜨리고, 지운 표 행을 빈 행으로 남긴다.
"""
from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

from lxml import etree

_PART = re.compile(r"word/(?:document\d*|footnotes|endnotes|header\d*|footer\d*)\.xml$", re.I)
_MARK = re.compile(rb"<(?:\w+:)?(?:del|ins|moveFrom|moveTo|cellDel)[\s/>]")
_REMOVE = {"del", "moveFrom"}
_UNWRAP = {"ins", "moveTo"}


def _name(el) -> str:
    if not isinstance(el.tag, str):
        return ""
    q = etree.QName(el)
    return q.localname if "wordprocessingml" in (q.namespace or "") else ""


def _child(el, name: str):
    return next((c for c in el if _name(c) == name), None) if el is not None else None


def _drop(el) -> None:
    """lxml 의 remove 는 뒤따르는 글(tail)도 지우므로 앞으로 옮겨 둔다."""
    parent, prev = el.getparent(), el.getprevious()
    if el.tail:
        if prev is not None:
            prev.tail = (prev.tail or "") + el.tail
        else:
            parent.text = (parent.text or "") + el.tail
        el.tail = None
    parent.remove(el)


def _ensure_paragraph(cell) -> None:
    if not any(_name(c) in ("p", "tbl", "sdt") for c in cell):
        etree.SubElement(cell, etree.QName(etree.QName(cell).namespace, "p"))


def _accept(root) -> int:
    removed = 0
    # 1) 지운 표 행과 칸
    for tr in [e for e in root.iter() if _name(e) == "tr"]:
        if _child(_child(tr, "trPr"), "del") is not None:
            _drop(tr)
            removed += 1
    for tc in [e for e in root.iter() if _name(e) == "tc"]:
        if _child(_child(tc, "tcPr"), "cellDel") is not None:
            for c in [c for c in tc if _name(c) != "tcPr"]:
                _drop(c)
            _ensure_paragraph(tc)
            removed += 1
    for tbl in [e for e in root.iter() if _name(e) == "tbl"]:
        if tbl.getparent() is not None and not any(_name(e) == "tr" for e in tbl.iter()):
            _drop(tbl)
    # 2) 문단 끝 표시가 지워진 문단. 내용은 다음 문단 앞에 이어 붙인다.
    ended = [
        p for p in root.iter()
        if _name(p) == "p" and any(_child(_child(_child(p, "pPr"), "rPr"), n) is not None for n in _REMOVE)
    ]
    # 3) 지운 글과 옮기기 전 글을 빼고, 넣은 글과 옮긴 글은 표시만 벗긴다.
    for el in [e for e in root.iter() if _name(e) in _REMOVE]:
        if _name(el.getparent()) not in ("rPr", "trPr"):
            removed += 1
        _drop(el)
    for el in [e for e in root.iter() if _name(e) in _UNWRAP]:
        parent = el.getparent()
        at = parent.index(el)
        for i, c in enumerate(list(el)):
            parent.insert(at + i, c)
        _drop(el)
    for p in ended:
        content = [c for c in p if _name(c) != "pPr"]
        nxt = p.getnext()
        if nxt is not None and _name(nxt) == "p":
            at = 1 if _child(nxt, "pPr") is not None else 0
            for i, c in enumerate(content):
                nxt.insert(at + i, c)
            _drop(p)
        elif not any(_name(c) == "r" for c in p.iter()):
            cell = p.getparent()
            _drop(p)
            if _name(cell) == "tc":
                _ensure_paragraph(cell)
    return removed


def accept_revisions(path: str | Path) -> tuple[bytes, int] | None:
    """변경 추적이 있으면 (적용한 docx, 뺀 곳의 수), 없으면 None."""
    with zipfile.ZipFile(path) as zin:
        changed: dict[str, bytes] = {}
        removed = 0
        for n in zin.namelist():
            if not _PART.search(n):
                continue
            data = zin.read(n)
            if data[:2] in (b"\xff\xfe", b"\xfe\xff") or _MARK.search(data):
                root = etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True))
                removed += _accept(root)
                changed[n] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
        if not changed:
            return None
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                zout.writestr(info, changed[info.filename] if info.filename in changed else zin.read(info))
    return buf.getvalue(), removed
