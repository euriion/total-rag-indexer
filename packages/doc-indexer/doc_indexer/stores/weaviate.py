"""Weaviate. 벡터는 직접 만들어 넣으므로 Weaviate 의 벡터화 기능은 쓰지 않는다."""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict

import weaviate
from weaviate.classes.config import Configure, DataType, Property, Tokenization, VectorDistances
from weaviate.classes.data import DataObject
from weaviate.classes.init import Auth
from weaviate.classes.query import Filter, MetadataQuery

from ..config import ConfigError, env
from ..model import Hit, VectorRow

_FIELD = Tokenization.FIELD  # 통째로 비교하는 값


class WeaviateStore:
    def __init__(self, collection: str, host: str, http_port: int = 443, grpc_port: int = 443, secure: bool = True,
                 grpc_host: str | None = None, api_key_env: str | None = None):
        key = env(api_key_env)
        self.name = collection[:1].upper() + collection[1:]  # Weaviate 가 첫 글자를 대문자로 바꾼다
        self.target = f"weaviate:{host}:{http_port}/{self.name}"
        self.destination = self.target
        self.client = weaviate.connect_to_custom(
            host, http_port, secure, grpc_host or host, grpc_port, secure, auth_credentials=Auth.api_key(key) if key else None)
        self.col = self.client.collections.get(self.name)

    def close(self) -> None:
        self.client.close()

    def ensure(self, model: str, dimension: int, create: bool) -> None:
        signature = json.dumps({"embed_model": model, "dimension": dimension})
        if not self.client.collections.exists(self.name):
            if not create:
                raise ConfigError(f"Weaviate 에 {self.name} 이(가) 없습니다. 먼저 init 을 실행하세요")
            text = lambda n, tok=_FIELD, search=False: Property(  # noqa: E731
                name=n, data_type=DataType.TEXT, tokenization=tok, index_searchable=search, index_filterable=not search)
            num = lambda n: Property(name=n, data_type=DataType.INT)  # noqa: E731
            self.client.collections.create(
                self.name, description=signature,
                vector_config=Configure.Vectors.self_provided(
                    vector_index_config=Configure.VectorIndex.hnsw(distance_metric=VectorDistances.COSINE)),
                properties=[
                    text("chunk_id"), text("doc_id"), text("run_id"), text("source"), text("name"), text("uri"),
                    num("chunk_index"), text("text", Tokenization.WORD, True), text("content", Tokenization.WORD, True),
                    Property(name="headings", data_type=DataType.TEXT_ARRAY, tokenization=_FIELD),
                    num("page_start"), num("page_end"), num("token_count"), text("embed_model"),
                    Property(name="needs_review", data_type=DataType.BOOL),
                ])
        elif (have := self.col.config.get().description) != signature:
            raise ConfigError(f"Weaviate 의 {self.name} 은(는) 다른 모델로 만들어졌습니다: {have}")

    def write(self, rows: list[VectorRow]) -> None:
        for i in range(0, len(rows), 100):
            objects = []
            for r in rows[i:i + 100]:
                p = asdict(r)
                vector = p.pop("embedding")
                objects.append(DataObject(properties=p, vector=vector, uuid=uuid.uuid5(uuid.NAMESPACE_OID, r.chunk_id)))
            result = self.col.data.insert_many(objects)
            if result.has_errors:
                raise RuntimeError(f"Weaviate 저장 실패 {len(result.errors)}건: {next(iter(result.errors.values())).message}")

    def _delete(self, where) -> None:
        while True:  # 한 번에 지우는 수에 서버 상한이 있다
            r = self.col.data.delete_many(where=where)
            if r.failed:
                raise RuntimeError(f"Weaviate 삭제 실패 {r.failed}건")
            if not r.successful:
                return

    def delete_runs(self, doc_id: str, run_ids: list[str]) -> None:
        self._delete(Filter.by_property("doc_id").equal(doc_id) & Filter.by_property("run_id").contains_any(run_ids))

    def delete_document(self, doc_id: str) -> None:
        self._delete(Filter.by_property("doc_id").equal(doc_id))

    def search(self, vector: list[float], limit: int) -> list[Hit]:
        r = self.col.query.near_vector(near_vector=vector, limit=limit, return_metadata=MetadataQuery(distance=True))
        return [Hit(p["chunk_id"], p["doc_id"], p["run_id"], p["name"], p["uri"], p["text"], p.get("page_start"),
                    o.metadata.distance) for o in r.objects for p in [o.properties]]
