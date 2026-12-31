"""변환 모듈과 청킹 패키지의 연결 시험. OCR 모델이 필요한 pdf 와 이미지는 가짜 엔진으로 대신한다."""

import json
import shutil
import unicodedata
from pathlib import Path

import pytest

pytest.importorskip("layout_chunker")

from layout_chunker import Block, ChunkConfig, Chunker, Document  # noqa: E402

from total_rag_indexer.chunk import chunk_document  # noqa: E402

SAMPLES = Path(__file__).parent.parent / "sample-docs"


@pytest.fixture(scope="module")
def chunker():
    # 토크나이저를 내려받지 않도록 어절 수를 토큰 수로 쓴다
    return Chunker(ChunkConfig(500), count_tokens=lambda s: len(s.split()))


class FakeEngine:
    def parse(self, path):
        self.path = Path(path)
        return Document([Block("heading", "제1장 총칙", page=1), Block("text", "본문", page=1)], str(path), "fake")


def _files(extension: str) -> list[Path]:
    """샘플은 저장소에 없다. python sample-docs/download.py 로 받지 않았으면 빈 목록이다."""
    folder = SAMPLES / extension
    return sorted(folder.iterdir()) if folder.is_dir() else []


def sample(extension: str, name: str) -> Path:
    for path in _files(extension):
        if unicodedata.normalize("NFC", path.name) == name:
            return path
    pytest.skip(f"샘플이 없습니다: {name}")


def read(result) -> list[dict]:
    return [json.loads(line) for line in open(result.output, encoding="utf-8")]


def test_legacy_file_is_converted_then_chunked(tmp_path, chunker):
    source = sample("hwp", "공공요금_해명자료_2014.hwp")
    result = chunk_document(source, tmp_path, chunker=chunker)
    assert result.status == "chunked" and result.conversion.status == "converted"
    assert result.parsed_file.endswith(".hwpx")
    chunks = read(result)
    assert len(chunks) == result.chunks > 0
    assert {c["source"] for c in chunks} == {str(source)}  # 변환 결과가 아니라 원본을 가리킨다


def test_ancestor_headings_reach_the_chunk_file(tmp_path, chunker):
    source = tmp_path / "규정.md"
    source.write_text("# 여비 규정\n\n## 제1장 총칙\n\n### 제1조\n\n출장비를 정한다.\n", encoding="utf-8")
    chunk = read(chunk_document(source, tmp_path / "out", chunker=chunker))[-1]
    assert chunk["headings"] == ["여비 규정", "제1장 총칙", "제1조"]
    assert "제1장 총칙" in chunk["text"] and "제1장 총칙" not in chunk["content"]


def test_wrong_extension_is_parsed_as_real_format(tmp_path, chunker):
    source = tmp_path / "이름만다름.hwp"
    shutil.copyfile(_any_hwpx(), source)
    result = chunk_document(source, tmp_path / "out", chunker=chunker)
    assert result.status == "chunked" and result.parsed_file.endswith(".hwpx")
    assert result.warnings  # 확장자가 다르다고 알린다


def _any_hwpx() -> Path:
    from total_rag_indexer.convert.detect import detect

    for path in _files("hwpx"):
        if not detect(path).encrypted:
            return path
    pytest.skip("hwpx 샘플이 없습니다")


@pytest.mark.parametrize("name, head", [("a.pdf", b"%PDF-1.7\n"), ("a.jpeg", b"\xff\xd8\xff\xe0"), ("a.png", b"\x89PNG\r\n\x1a\n")])
def test_pdf_and_images_go_straight_to_the_engine(tmp_path, chunker, name, head):
    source, engine = tmp_path / name, FakeEngine()
    source.write_bytes(head)
    result = chunk_document(source, tmp_path / "out", engine=engine, chunker=chunker)
    assert result.status == "chunked" and engine.path == source


def test_failures_are_reported_not_raised(tmp_path, chunker):
    broken = tmp_path / "broken.docx"
    broken.write_bytes(b"PK\x03\x04 not a zip")
    assert chunk_document(broken, tmp_path / "out", chunker=chunker).status in ("failed", "unsupported")
    empty = tmp_path / "empty.txt"
    empty.write_text("")
    assert chunk_document(empty, tmp_path / "out", chunker=chunker).status == "empty"
    other = tmp_path / "a.zip"
    other.write_bytes(b"\x00\x01")
    assert chunk_document(other, tmp_path / "out", chunker=chunker).status == "unsupported"
