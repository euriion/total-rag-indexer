"""레이아웃 기반 계층 청킹. Agent Search 의 chunkSize / includeAncestorHeadings 에 대응한다."""
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, replace

from .model import Block, Document
from .readings import annotate, is_korean_text
from .tokens import TokenCounter, gemma_counter


@dataclass(frozen=True)
class ChunkConfig:
    chunk_size: int = 500  # 상위 제목까지 포함한 상한. Agent Search 와 같은 100~500
    include_ancestor_headings: bool = True  # Agent Search 의 기본값은 False
    merge_below: int = 100  # 이보다 작은 절은 같은 상위 제목을 가진 다음 절과 합친다. 0 이면 끈다
    hanja_readings: bool = True  # 한자 옆에 한글 음을 붙인다: 江陵(강릉)

    def __post_init__(self) -> None:
        if not 100 <= self.chunk_size <= 500:
            raise ValueError("chunk_size 는 100~500 이어야 합니다 (Agent Search 와 같은 범위)")


@dataclass
class Chunk:
    id: str
    text: str  # 임베딩할 글. 상위 제목 포함
    content: str  # 상위 제목을 뺀 본문
    headings: list[str]  # 문서 제목부터 바로 위 제목까지
    token_count: int
    page_start: int | None = None
    page_end: int | None = None
    kinds: list[str] = field(default_factory=list)
    source: str = ""
    needs_review: bool = False  # 인식 결과가 의심스러운 쪽에서 나온 청크

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(eq=False)
class _Head:
    level: int
    text: str
    page: int | None

    @property
    def md(self) -> str:
        return "#" * min(self.level + 1, 6) + " " + self.text


@dataclass
class _Section:
    path: tuple[_Head, ...]  # 자기 제목 포함
    lead: list[_Head]  # 본문이 없어 아직 출력되지 않은 상위 제목과 자기 제목
    blocks: list[Block]


@dataclass
class _Draft:
    path: tuple[_Head, ...]
    parts: list[str]
    pages: list[int]
    kinds: list[str]
    whole: bool = False  # 한 절이 통째로 들어 있는가
    merged: bool = False  # 형제 절을 합친 것인가


def _sections(blocks: list[Block]) -> list[_Section]:
    out: list[_Section] = []
    stack: list[_Head] = []
    cur = _Section((), [], [])
    for b in blocks:
        if b.kind not in ("title", "heading"):
            cur.blocks.append(b)
            continue
        text = " ".join(b.text.split())
        if not text:
            continue
        if b.level is None:
            raise ValueError("제목 단계가 없습니다. 먼저 assign_levels 를 호출하세요")
        head = _Head(b.level, text, b.page)
        pending = cur.lead if not cur.blocks else []
        while stack and stack[-1].level >= head.level:
            stack.pop()
        if cur.blocks or any(h not in stack for h in pending):
            out.append(cur)  # 하위 제목 없이 끝난 빈 제목도 버리지 않는다
            pending = []
        stack.append(head)
        cur = _Section(tuple(stack), [*pending, head], [])
    if cur.blocks or cur.lead:
        out.append(cur)
    return out


def _cell(s: str) -> str:
    return " ".join(s.split()).replace("|", "\\|")


def _table_head(rows: list[list[str]], n: int) -> tuple[list[str], str]:
    cols = []
    for col in zip(*rows[:n]):
        names = list(dict.fromkeys(_cell(c) for c in col if c.strip()))
        cols.append(" / ".join(names))
    return cols, "| " + " | ".join(cols) + " |\n" + "|" + " --- |" * len(cols)


_SENTENCE = re.compile(r"(?<=[^\d\s][.!?。！？])\s+|\n+")


class Chunker:
    def __init__(self, config: ChunkConfig | None = None, count_tokens: TokenCounter | None = None):
        self.config = config or ChunkConfig()
        self.count = count_tokens or gemma_counter()

    def chunk(self, doc: Document) -> list[Chunk]:
        drafts: list[_Draft] = []
        for sec in _sections(self._with_readings(doc.blocks)):
            drafts.extend(self._pack(sec))
        drafts = self._merge(drafts)
        doubtful = {p.page for p in doc.pages if p.needs_review}
        chunks = []
        for i, d in enumerate(drafts, 1):
            content = "\n\n".join(d.parts)
            text = self._prefix(d.path) + content
            chunks.append(
                Chunk(
                    id=f"c{i}",
                    text=text,
                    content=content,
                    headings=[h.text for h in d.path],
                    token_count=self.count(text),
                    page_start=min(d.pages, default=None),
                    page_end=max(d.pages, default=None),
                    kinds=list(dict.fromkeys(d.kinds)),
                    source=doc.source,
                    needs_review=bool(d.pages) and any(p in doubtful for p in range(min(d.pages), max(d.pages) + 1)),
                )
            )
        return chunks

    def _with_readings(self, blocks: list[Block]) -> list[Block]:
        """원래 Document 는 고치지 않고 음을 붙인 사본을 만든다."""
        if not self.config.hanja_readings or not is_korean_text(t for b in blocks for t in (b.text, *(c for r in b.rows or [] for c in r))):
            return blocks
        return [replace(b, text=b.text if b.kind == "code" else annotate(b.text),
                        rows=[[annotate(c) for c in r] for r in b.rows] if b.rows else b.rows) for b in blocks]

    # -- 상위 제목 --------------------------------------------------------
    def _prefix(self, path: tuple[_Head, ...]) -> str:
        """상위 제목 묶음. 청크의 절반을 넘으면 가장 위 제목부터 뺀다. 전체 경로는 headings 에 남는다."""
        if not self.config.include_ancestor_headings or not path:
            return ""
        limit = self.config.chunk_size // 2
        lines = [h.md for h in path]
        while len(lines) > 1 and self.count("\n".join(lines) + "\n\n") > limit:
            lines.pop(0)
        if self.count(lines[0] + "\n\n") > limit:
            lines = [self._cut(lines[0], limit - 2)[0]]
        return "\n".join(lines) + "\n\n"

    # -- 한 절을 크기에 맞게 담기 -------------------------------------------
    def _pack(self, sec: _Section) -> list[_Draft]:
        prefix = self._prefix(sec.path)
        size = self.config.chunk_size
        parts: list[str] = []
        pages: list[int] = []
        kinds: list[str] = []
        done: list[_Draft] = []

        def fits(extra: str) -> bool:
            return self.count(prefix + "\n\n".join([*parts, extra])) <= size

        def flush() -> None:
            nonlocal parts, pages, kinds
            if parts:
                done.append(_Draft(sec.path, parts, pages, kinds))
            parts, pages, kinds = [], [], []

        def add(piece: str, b: Block | None) -> None:
            parts.append(piece)
            if b is not None:
                pages.extend(p for p in (b.page, b.page_end) if p)
                kinds.append(b.kind)

        if not prefix:
            # 상위 제목을 끈 경우에도 제목 글 자체는 처음 나온 자리에 남긴다.
            for h in sec.lead:
                for piece in self._split_text(h.md, size):
                    if not fits(piece):
                        flush()
                    parts.append(piece)
                if h.page:
                    pages.append(h.page)
        for b in sec.blocks:
            if b.kind == "table" and b.rows:
                for piece in self._table_pieces(b, prefix, parts):
                    if not fits(piece):
                        flush()
                    add(piece, b)
                continue
            text = b.text.strip()
            if not text:
                continue
            if b.kind == "list_item" and not re.match(r"\s*(?:[-*•·○□▪]|\(?[\w가-힣]{1,3}[.)]|[①-⑳])", text):
                text = "- " + text
            if fits(text):
                add(text, b)
                continue
            budget = size - self.count(prefix) - 2
            if self.count(text) <= budget:
                flush()
                add(text, b)
                continue
            for piece in self._split_text(text, budget):
                if not fits(piece):
                    flush()
                add(piece, b)
        if not sec.blocks and prefix:
            # 본문이 없는 마지막 제목: 경로만으로 청크를 만든다.
            head = sec.path[-1]
            return [_Draft(sec.path[:-1], [p], [head.page] if head.page else [], ["heading"])
                    for p in self._split_text(head.md, size - self.count(self._prefix(sec.path[:-1])) - 2)]
        flush()
        if len(done) == 1:
            done[0].whole = True
        return done

    # -- 긴 글 나누기 ------------------------------------------------------
    def _split_text(self, text: str, budget: int) -> list[str]:
        if self.count(text) <= budget:
            return [text]
        out: list[str] = []
        buf = ""
        for sent in (s.strip() for s in _SENTENCE.split(text)):
            if not sent:
                continue
            joined = f"{buf} {sent}" if buf else sent
            if self.count(joined) <= budget:
                buf = joined
                continue
            if buf:
                out.append(buf)
            buf = ""
            while self.count(sent) > budget:
                head, sent = self._cut(sent, budget)
                out.append(head)
            buf = sent
        if buf:
            out.append(buf)
        return out

    def _cut(self, text: str, budget: int) -> tuple[str, str]:
        """문장 하나가 상한보다 길 때 띄어쓰기 위치에서, 없으면 글자 위치에서 자른다."""
        lo, hi = 1, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.count(text[:mid]) <= budget:
                lo = mid
            else:
                hi = mid - 1
        if lo < len(text):
            space = text.rfind(" ", 0, lo + 1)
            if space > lo // 2:
                lo = space
        return text[:lo].strip(), text[lo:].strip()

    # -- 표 ----------------------------------------------------------------
    def _table_pieces(self, b: Block, prefix: str, before: list[str]) -> Iterator[str]:
        """행 단위로 나누고 조각마다 머리글 행을 다시 붙인다."""
        rows = [r for r in b.rows or [] if any(c.strip() for c in r)]
        if not rows:
            return
        n_head = min(b.header_rows, len(rows) - 1) if len(rows) > 1 else 0
        cols, head = _table_head(rows, n_head) if n_head else ([], "")
        body = rows[n_head:]
        budget = self.config.chunk_size - self.count(prefix) - 2
        lines = ["| " + " | ".join(_cell(c) for c in r) + " |" for r in body]
        if not head:
            head_block = ""
        else:
            head_block = head + "\n"
        whole = head_block + "\n".join(lines)
        if self.count(whole) <= budget:
            yield whole
            return
        # 첫 조각은 앞 문단과 같은 청크의 남은 자리를 쓴다.
        used = "\n\n".join(before) + "\n\n" if before else ""
        room = budget - self.count(used) if used else budget
        if room < self.count(head_block) + budget // 4:
            room = budget
        buf: list[str] = []
        for line, row in zip(lines, body):
            if self.count(head_block + line) > budget:
                # 한 행이 너무 길면 "열 이름: 값" 글로 풀어서 나눈다.
                if buf:
                    yield head_block + "\n".join(buf)
                    buf, room = [], budget
                cells = [
                    f"{cols[i]}: {' '.join(c.split())}" if cols and cols[i] else " ".join(c.split())
                    for i, c in enumerate(row) if c.strip()
                ]
                yield from self._split_text("\n".join(cells), budget)
                continue
            if buf and self.count(head_block + "\n".join([*buf, line])) > room:
                yield head_block + "\n".join(buf)
                buf, room = [], budget
            buf.append(line)
        if buf:
            yield head_block + "\n".join(buf)

    # -- 작은 절 합치기 ------------------------------------------------------
    def _merge(self, drafts: list[_Draft]) -> list[_Draft]:
        """merge_below 보다 작은 '제1조', '제2조' 를 같은 장 안에서 합친다. 장이 다르면 합치지 않는다."""
        out: list[_Draft] = []
        for d in drafts:
            prev = out[-1] if out else None
            if prev and prev.whole and d.whole and len(d.path) > 1:
                parent = d.path[:-1]
                first = prev.path == parent and prev.merged
                sibling = first or (len(prev.path) == len(d.path) and prev.path[:-1] == parent)
                small = min(self._size(prev), self._size(d)) < self.config.merge_below
                if sibling and small:
                    left = prev.parts if first or not self.config.include_ancestor_headings else [prev.path[-1].md, *prev.parts]
                    right = [d.path[-1].md, *d.parts] if self.config.include_ancestor_headings else d.parts
                    joined = _Draft(parent, [*left, *right], prev.pages + d.pages, prev.kinds + d.kinds, True, True)
                    if self._size(joined) <= self.config.chunk_size:
                        out[-1] = joined
                        continue
            out.append(d)
        return out

    def _size(self, d: _Draft) -> int:
        return self.count(self._prefix(d.path) + "\n\n".join(d.parts))
