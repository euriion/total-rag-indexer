"""시험용 임베딩. 설정의 type 에 "helpers:HashEmbedder" 로 적어 쓴다."""
import hashlib
import math
import os
import time
from pathlib import Path
from types import SimpleNamespace


class HashEmbedder:
    destination = "시험용"

    def __init__(self, dimension: int = 128, model: str = "hash-test"):
        self.model, self.dimension = model, dimension

    def _v(self, text: str) -> list[float]:
        v = [0.0] * self.dimension
        for a, b in zip(text, text[1:]):
            v[int(hashlib.md5((a + b).encode()).hexdigest(), 16) % self.dimension] += 1
        n = math.sqrt(sum(x * x for x in v)) or 1
        return [x / n for x in v]

    def embed_documents(self, texts, title):
        return [self._v(t) for t in texts]

    def embed_query(self, text):
        return self._v(text)


class FileStore:
    """여러 프로세스가 함께 보는 시험용 벡터 저장소."""
    target = destination = "file"

    def __init__(self, path: str):
        self.dir = Path(path)
        self.dir.mkdir(exist_ok=True)

    def ensure(self, *a):
        pass

    def write(self, rows):
        for r in rows:
            (self.dir / f"{r.doc_id}.{r.run_id}.{r.chunk_index}").write_text(r.text, "utf-8")

    def delete_runs(self, doc_id, run_ids):
        for r in run_ids:
            for p in self.dir.glob(f"{doc_id}.{r}.*"):
                p.unlink()

    def delete_document(self, doc_id):
        for p in self.dir.glob(f"{doc_id}.*"):
            p.unlink()


def killer(path, out):
    os._exit(9)


def slow(path, out):
    time.sleep(1)
    return SimpleNamespace(status="failed", error="시험용 실패")


def broken(path, out):
    raise RuntimeError("잠깐 고장")
