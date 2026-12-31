"""이 컴퓨터 한 대로 색인 파이프라인을 써 볼 때의 임베딩과 벡터 저장소.

클라우드 계정 없이 doc-indexer 를 돌리기 위한 것이다. 설정 파일의 type 에 "모듈:클래스" 로 적어 쓴다.

- OnnxGemmaEmbedder: EmbeddingGemma 2 의 8비트 ONNX 판. Intel Mac 에는 원래 판이 요구하는 PyTorch 가 없다.
- PostgresStore: 상태 DB 와 같은 PostgreSQL 에 벡터를 넣는다. 검색할 때 모든 벡터를 읽어 비교하므로
  문서가 많은 운영 환경에서는 BigQuery, Firestore, Weaviate 를 쓴다.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import numpy as np
import psycopg
from doc_indexer.config import ConfigError, env
from doc_indexer.embedders.common import as_document, as_query
from doc_indexer.model import Hit, VectorRow

_MAX_TOKENS = 8192  # 모델이 받는 최대 길이


class OnnxGemmaEmbedder:
    dimension = 768

    def __init__(self, path: str, batch_size: int = 8):
        """path 는 onnx-community/embeddinggemma-2-ONNX 를 받아 둔 폴더."""
        import onnxruntime
        from tokenizers import Tokenizer

        folder = Path(path).expanduser()
        if not (folder / "tokenizer.json").exists():
            raise ConfigError(f"임베딩 모델이 없습니다: {folder}")
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json")).compile()
        self.pad = self.tokenizer.token_to_id("<pad>") or 0
        self.session = onnxruntime.InferenceSession(
            str(folder / "onnx" / "model_quantized.onnx"), providers=["CPUExecutionProvider"])
        self.batch_size = batch_size
        # 8비트로 줄인 판의 벡터는 원래 판과 조금 달라 같은 색인에 섞지 않도록 이름을 구분한다
        self.model = "google/embeddinggemma-2 (onnx 8bit)"
        self.destination = "이 컴퓨터 안 (EmbeddingGemma 2, ONNX Runtime)"

    def _ids(self, text: str) -> list[int]:
        ids = list(self.tokenizer.encode(text, truncation=None, padding=None).ids)
        return ids if len(ids) <= _MAX_TOKENS else ids[: _MAX_TOKENS - 1] + ids[-1:]  # 끝 표시는 남긴다

    def _embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = [[] for _ in texts]
        # 길이가 비슷한 것끼리 묶어야 빈자리를 덜 계산한다
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        no_media = {f"{kind}_features": np.zeros((0, 512), np.float32) for kind in ("image", "video", "audio")}
        for at in range(0, len(order), self.batch_size):
            picked = order[at : at + self.batch_size]
            # 길이 맞추기는 아래 _ids 의 자르기와 함께 직접 한다
            ids = [self._ids(texts[i]) for i in picked]
            width = max(map(len, ids))
            vectors = self.session.run(["sentence_embedding"], {
                "input_ids": np.array([x + [self.pad] * (width - len(x)) for x in ids], np.int64),
                "attention_mask": np.array([[1] * len(x) + [0] * (width - len(x)) for x in ids], np.int64),
                **no_media,
            })[0].astype(np.float64)
            norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            if not np.all(norms > 0):  # NaN 도 여기서 걸린다
                raise RuntimeError("임베딩 결과가 0 이거나 숫자가 아닙니다")
            for i, vector in zip(picked, vectors / norms):
                out[i] = vector.tolist()
        return out

    def embed_documents(self, texts: list[str], title: str) -> list[list[float]]:
        return self._embed([as_document(t, title) for t in texts])

    def embed_query(self, text: str) -> list[float]:
        return self._embed([as_query(text)])[0]


class PostgresStore:
    _COLUMNS = ("chunk_id", "doc_id", "run_id", "source", "name", "uri", "chunk_index", "text", "content", "headings",
                "page_start", "page_end", "token_count", "needs_review", "embed_model", "embedding")

    def __init__(self, dsn_env: str = "DATABASE_URL", table: str = "chunks"):
        if not table.isidentifier():
            raise ConfigError(f"표 이름으로 쓸 수 없습니다: {table}")
        self.dsn = env(dsn_env)
        self.table = f'local_index."{table}"'
        self.target = f"postgres:{table}"
        self.destination = f"이 컴퓨터의 PostgreSQL ({self.table})"

    def _connect(self):
        return psycopg.connect(self.dsn)

    def ensure(self, model: str, dimension: int, create: bool) -> None:
        signature = json.dumps({"embed_model": model, "dimension": dimension})
        with self._connect() as c:
            if c.execute("SELECT to_regclass(%s)", (self.table,)).fetchone()[0] is None:
                if not create:
                    raise ConfigError(f"{self.table} 이(가) 없습니다. 먼저 init 을 실행하세요")
                c.execute("CREATE SCHEMA IF NOT EXISTS local_index")
                c.execute(f"""CREATE TABLE {self.table} (
                    chunk_id text PRIMARY KEY, doc_id text NOT NULL, run_id text NOT NULL, source text NOT NULL,
                    name text NOT NULL, uri text NOT NULL, chunk_index int NOT NULL, text text NOT NULL,
                    content text NOT NULL, headings text[] NOT NULL, page_start int, page_end int,
                    token_count int NOT NULL, needs_review boolean NOT NULL, embed_model text NOT NULL,
                    embedding real[] NOT NULL)""")
                c.execute(f"CREATE INDEX ON {self.table} (doc_id, run_id)")
                c.execute(psycopg.sql.SQL("COMMENT ON TABLE {} IS {}").format(
                    psycopg.sql.SQL(self.table), psycopg.sql.Literal(signature)))
            have = c.execute("SELECT obj_description(to_regclass(%s))", (self.table,)).fetchone()[0]
            if have != signature:
                raise ConfigError(f"{self.table} 은(는) 다른 모델로 만들어졌습니다: {have}")

    def write(self, rows: list[VectorRow]) -> None:
        names = ", ".join(self._COLUMNS)
        marks = ", ".join(f"%({n})s" for n in self._COLUMNS)
        updates = ", ".join(f"{n} = EXCLUDED.{n}" for n in self._COLUMNS[1:])
        with self._connect() as c, c.cursor() as cursor:
            cursor.executemany(
                f"INSERT INTO {self.table} ({names}) VALUES ({marks}) ON CONFLICT (chunk_id) DO UPDATE SET {updates}",
                # PostgreSQL 글에는 NUL 문자를 담을 수 없다
                [{k: v.replace("\0", "") if isinstance(v, str) else v for k, v in asdict(r).items()} for r in rows])

    def delete_runs(self, doc_id: str, run_ids: list[str]) -> None:
        with self._connect() as c:
            c.execute(f"DELETE FROM {self.table} WHERE doc_id = %s AND run_id = ANY(%s)", (doc_id, [str(r) for r in run_ids]))

    def delete_document(self, doc_id: str) -> None:
        with self._connect() as c:
            c.execute(f"DELETE FROM {self.table} WHERE doc_id = %s", (doc_id,))

    def search(self, vector: list[float], limit: int) -> list[Hit]:
        with self._connect() as c:
            rows = c.execute(f"SELECT chunk_id, embedding FROM {self.table}").fetchall()
            if not rows:
                return []
            distance = 1 - np.array([r[1] for r in rows], np.float32) @ np.array(vector, np.float32)
            best = {rows[i][0]: float(distance[i]) for i in np.argsort(distance)[:limit]}
            found = c.execute(
                f"SELECT chunk_id, doc_id, run_id, name, uri, text, page_start FROM {self.table} WHERE chunk_id = ANY(%s)",
                (list(best),)).fetchall()
        return sorted((Hit(*r, best[r[0]]) for r in found), key=lambda h: h.distance)
