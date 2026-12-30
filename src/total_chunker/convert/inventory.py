"""변환 결과 안에 무엇이 들었는지 센다 (글, 제목, 표, 그림).

다음 단계인 레이아웃 파서와 OCR 파서가 제목, 표, 그림에 기대므로 이 숫자를 변환 품질의 기준으로 쓴다.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from lxml import etree

_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)


@dataclass
class Inventory:
    units: int = 0  # docx/hwpx 는 구역, pptx 는 슬라이드, xlsx 는 시트 수
    text_chars: int = 0  # 공백을 뺀 글자 수
    headings: int = 0
    tables: int = 0
    images: int = 0
    broken_images: int = 0  # 참조는 있는데 그림 파일이 없는 경우


def take_inventory(path: Path, kind: str) -> Inventory:
    """파일이 깨졌으면 예외를 던진다."""
    with zipfile.ZipFile(path) as z:
        return {"docx": _docx, "pptx": _pptx, "xlsx": _xlsx, "hwpx": _hwpx}[kind](z)


def _root(z: zipfile.ZipFile, name: str):
    return etree.fromstring(z.read(name), _PARSER)


def _name(element) -> str:
    return etree.QName(element).localname if isinstance(element.tag, str) else ""


def _attr(element, name: str) -> str | None:
    """네임스페이스와 상관없이 속성을 읽는다."""
    for key, value in element.attrib.items():
        if key.rsplit("}", 1)[-1] == name:
            return value
    return None


def _length(text: str | None) -> int:
    return len(re.sub(r"\s+", "", text or ""))


def _parts(z: zipfile.ZipFile, pattern: str) -> list[str]:
    found = [n for n in z.namelist() if re.fullmatch(pattern, n)]
    return sorted(found, key=lambda n: int(re.findall(r"\d+", n)[-1]))


def _image_targets(z: zipfile.ZipFile, part: str) -> dict[str, bool]:
    """관계 파일에서 그림 관계 id 별로 실제 파일이 있는지 확인한다."""
    folder, name = part.rsplit("/", 1)
    rels = f"{folder}/_rels/{name}.rels"
    names = set(z.namelist())
    result: dict[str, bool] = {}
    if rels not in names:
        return result
    for rel in _root(z, rels):
        if not (rel.get("Type") or "").endswith("/image"):
            continue
        target = rel.get("Target") or ""
        full = target.lstrip("/") if target.startswith("/") else _resolve(folder, target)
        result[rel.get("Id")] = rel.get("TargetMode") == "External" or full in names
    return result


def _resolve(folder: str, target: str) -> str:
    parts = folder.split("/")
    for piece in target.split("/"):
        if piece == "..":
            parts.pop()
        elif piece != ".":
            parts.append(piece)
    return "/".join(parts)


# ── 형식별 집계 ──


def _docx(z: zipfile.ZipFile) -> Inventory:
    heading_styles = set()
    if "word/styles.xml" in z.namelist():
        for style in _root(z, "word/styles.xml"):
            if _name(style) != "style":
                continue
            label = next((_attr(c, "val") for c in style if _name(c) == "name"), "") or ""
            if label.lower().startswith("heading") or any(_is_outline(e) for e in style.iter()):
                heading_styles.add(_attr(style, "styleId"))
    inv = Inventory(units=1)
    targets = _image_targets(z, "word/document.xml")
    for e in _without_fallback(_root(z, "word/document.xml")):
        tag = _name(e)
        if tag == "t":
            inv.text_chars += _length(e.text)
        elif tag == "tbl":
            inv.tables += 1
        elif tag == "p":
            props = next((c for c in e if _name(c) == "pPr"), None)
            text = "".join(t.text or "" for t in e.iter() if _name(t) == "t")
            if props is not None and _length(text):
                style = next((_attr(c, "val") for c in props if _name(c) == "pStyle"), None)
                inv.headings += style in heading_styles or any(_is_outline(c) for c in props)
        else:
            _count_image(e, tag, targets, inv)
    return inv


def _is_outline(element) -> bool:
    # outlineLvl 9 는 "본문" 이라는 뜻이라 제목이 아니다
    return _name(element) == "outlineLvl" and (_attr(element, "val") or "9") != "9"


def _without_fallback(root):
    """같은 도형을 두 번 세지 않도록 옛 버전용 대체 내용(mc:Fallback)을 건너뛴다."""
    stack = [root]
    while stack:
        e = stack.pop()
        if _name(e) == "Fallback":
            continue
        yield e
        stack.extend(reversed(e))


def _count_image(element, tag: str, targets: dict[str, bool], inv: Inventory) -> None:
    if tag in ("blip", "imagedata"):
        ref = _attr(element, "embed") or _attr(element, "id") or _attr(element, "link")
        if ref:
            inv.images += 1
            inv.broken_images += not targets.get(ref, False)


def _pptx(z: zipfile.ZipFile) -> Inventory:
    slides = _parts(z, r"ppt/slides/slide\d+\.xml")
    inv = Inventory(units=len(slides))
    for part in slides:
        targets = _image_targets(z, part)
        for e in _without_fallback(_root(z, part)):
            tag = _name(e)
            if tag == "t":
                inv.text_chars += _length(e.text)
            elif tag == "tbl":
                inv.tables += 1
            elif tag == "sp":
                is_title = any(_name(c) == "ph" and c.get("type") in ("title", "ctrTitle") for c in e.iter())
                inv.headings += is_title and any(_length(c.text) for c in e.iter() if _name(c) == "t")
            else:
                _count_image(e, tag, targets, inv)
    return inv


def _xlsx(z: zipfile.ZipFile) -> Inventory:
    names = z.namelist()
    shared: list[int] = []
    if "xl/sharedStrings.xml" in names:
        for si in _root(z, "xl/sharedStrings.xml"):
            shared.append(sum(_length(t.text) for t in si.iter() if _name(t) == "t"))
    sheets = _parts(z, r"xl/worksheets/sheet\d+\.xml")
    inv = Inventory(units=len(sheets))
    for part in sheets:
        has_cell = False
        for c in _root(z, part).iter():
            if _name(c) != "c":
                continue
            value = next((v.text for v in c if _name(v) == "v"), None)
            if c.get("t") == "s" and value is not None:
                size = shared[int(value)]
            elif c.get("t") == "inlineStr":
                size = sum(_length(t.text) for t in c.iter() if _name(t) == "t")
            else:
                size = _length(value)
            inv.text_chars += size
            has_cell = has_cell or size > 0
        inv.tables += has_cell  # 내용이 있는 시트 하나를 표 하나로 본다
    for part in _parts(z, r"xl/drawings/drawing\d+\.xml"):
        targets = _image_targets(z, part)
        for e in _without_fallback(_root(z, part)):
            _count_image(e, _name(e), targets, inv)
    return inv


def _hwpx(z: zipfile.ZipFile) -> Inventory:
    names = set(z.namelist())
    header = _root(z, "Contents/header.xml")
    outline = set()  # 한글의 "개요" 문단 모양. 개요 = 한글에서 제목 단계를 매기는 기능
    styles = set()
    for e in header.iter():
        if _name(e) == "paraPr" and any(
            _name(c) == "heading" and c.get("type") == "OUTLINE" for c in e.iter()
        ):
            outline.add(e.get("id"))
        elif _name(e) == "style" and re.match(r"(개요|outline)\s*\d", e.get("name") or "", re.I):
            styles.add(e.get("id"))
    items = {
        e.get("id"): e.get("href") for e in _root(z, "Contents/content.hpf").iter() if _name(e) == "item"
    }
    sections = _parts(z, r"Contents/section\d+\.xml")
    if not sections:
        raise ValueError("hwpx 안에 본문이 없습니다")
    inv = Inventory(units=len(sections))
    for part in sections:
        for e in _root(z, part).iter():
            tag = _name(e)
            if tag == "t":
                inv.text_chars += _length("".join(e.itertext()))
            elif tag == "tbl":
                inv.tables += 1
            elif tag == "pic":
                inv.images += 1
                ref = next((c.get("binaryItemIDRef") for c in e.iter() if _name(c) == "img"), None)
                inv.broken_images += items.get(ref) not in names
            elif tag == "p" and (e.get("paraPrIDRef") in outline or e.get("styleIDRef") in styles):
                own = "".join(
                    "".join(t.itertext()) for run in e if _name(run) == "run" for t in run if _name(t) == "t"
                )
                inv.headings += _length(own) > 0
    return inv
