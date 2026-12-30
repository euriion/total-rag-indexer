"""txt 읽기. 스타일이 없으므로 번호와 줄 배치만으로 제목을 찾는다."""
from __future__ import annotations

from pathlib import Path

from ..headings import looks_like_heading, marker
from ..model import Block, Document


def decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp949")  # 한국어 윈도우 메모장


def read_text(path: str | Path) -> Document:
    lines = decode(Path(path).read_bytes()).splitlines()
    full = [(i, ln.strip()) for i, ln in enumerate(lines) if ln.strip()]
    fam = [marker(s) for _, s in full]
    blocks: list[Block] = []
    last_line = -2
    for k, (i, s) in enumerate(full):
        m = fam[k]
        name = m[0] if m else None
        prev_same = k > 0 and fam[k - 1] is not None and fam[k - 1][0] == name
        next_same = k + 1 < len(full) and fam[k + 1] is not None and fam[k + 1][0] == name
        # 같은 번호가 줄줄이 이어지면 목록이고, 번호 줄 뒤에 다른 내용이 오면 제목이다.
        if m and k + 1 < len(full) and not prev_same and not next_same and looks_like_heading(s, 50):
            blocks.append(Block("heading", s))
        elif m:
            blocks.append(Block("list_item", s))
        elif blocks and blocks[-1].kind == "text" and i == last_line + 1 and "\t" not in s:
            blocks[-1].text += "\n" + s
        elif k == 0 and looks_like_heading(s, 50) and len(full) > 1 and (full[1][0] > i + 1 or fam[1]):
            blocks.append(Block("title", s, level=0))
        else:
            blocks.append(Block("text", s))
        last_line = i
    return Document(blocks, str(path), "text")
