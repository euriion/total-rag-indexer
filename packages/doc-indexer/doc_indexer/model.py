"""단계 사이에 오가는 자료와 각 부품이 지켜야 할 약속."""
from __future__ import annotations

import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol


class PermanentError(Exception):
    """다시 시도해도 결과가 같은 오류. 암호가 걸린 문서, 지원하지 않는 형식 등."""


def nfc(text: str) -> str:
    """Mac 은 파일 이름의 한글을 자모로 풀어 저장한다. 사람이 친 글자와 비교하려면 합친 모양으로 맞춰야 한다."""
    return unicodedata.normalize("NFC", text)


@dataclass(frozen=True)
class SourceObject:
    key: str  # 저장소 안에서 문서를 가리키는 변하지 않는 값 (경로 또는 파일 ID)
    name: str  # 확장자가 있는 파일 이름
    version: str  # 내용이 바뀌면 반드시 달라지는 값
    uri: str = ""  # 사람이 원본을 찾아갈 주소. 비밀 값을 넣지 않는다
    size: int | None = None
    modified_at: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)  # fetch 에 필요한 값


class Source(Protocol):
    def list(self) -> Iterator[SourceObject]:
        """문서를 전부 돌려준다. 끝까지 못 읽으면 반드시 예외를 낸다(빠진 문서는 삭제로 보기 때문)."""

    def fetch(self, obj: SourceObject, path: Path) -> None: ...


class Embedder(Protocol):
    model: str  # 이 이름과 dimension 이 같아야 같은 색인에 담을 수 있다
    dimension: int
    destination: str  # 글이 전송되는 곳. check 명령이 보여 준다

    def embed_documents(self, texts: list[str], title: str) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...


@dataclass
class VectorRow:
    chunk_id: str
    doc_id: str
    run_id: str
    source: str
    name: str
    uri: str
    chunk_index: int
    text: str  # 임베딩한 글 (상위 제목 포함)
    content: str
    headings: list[str]
    page_start: int | None
    page_end: int | None
    token_count: int
    needs_review: bool  # 글자 인식이 의심스러운 쪽에서 나온 청크
    embed_model: str
    embedding: list[float]


@dataclass
class Hit:
    chunk_id: str
    doc_id: str
    run_id: str
    name: str
    uri: str
    text: str
    page_start: int | None
    distance: float  # 코사인 거리. 작을수록 가깝다


class VectorStore(Protocol):
    target: str  # 어느 테이블·컬렉션인지. 상태 DB 에 남겨 바뀌었는지 확인한다
    destination: str

    def ensure(self, model: str, dimension: int, create: bool) -> None:
        """담을 곳이 있고 모델과 차원이 맞는지 확인한다. create 면 없을 때 만든다."""

    def write(self, rows: list[VectorRow]) -> None: ...
    def delete_runs(self, doc_id: str, run_ids: list[str]) -> None: ...
    def delete_document(self, doc_id: str) -> None: ...
    def search(self, vector: list[float], limit: int) -> list[Hit]: ...
