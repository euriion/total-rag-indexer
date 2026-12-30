"""BigQuery 벡터 검색.

스트리밍으로 넣은 행은 한동안 지울 수 없으므로 INSERT 문으로 넣는다. 옛 청크를 바로 지울 수 있어야 한다.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import asdict

from google.api_core.exceptions import NotFound
from google.cloud import bigquery

from ..config import ConfigError
from ..model import Hit, VectorRow

_STRINGS = ["chunk_id", "doc_id", "run_id", "source", "name", "uri", "text", "content", "embed_model"]
_INTS = ["chunk_index", "page_start", "page_end", "token_count"]
_MAX_BYTES = 6_000_000  # 요청 하나의 상한(10MB)보다 작게


class BigQueryStore:
    def __init__(self, project: str, dataset: str, table: str, location: str, client: bigquery.Client | None = None):
        self.table = f"{project}.{dataset}.{table}"
        self.dataset, self.location = f"{project}.{dataset}", location
        self.client = client or bigquery.Client(project=project, location=location)
        self.target = f"bigquery:{self.table}"
        self.destination = f"Google Cloud {location} (BigQuery {self.table})"

    def ensure(self, model: str, dimension: int, create: bool) -> None:
        try:
            ds = self.client.get_dataset(self.dataset)
        except NotFound:
            if not create:
                raise ConfigError(f"BigQuery 데이터세트 {self.dataset} 이(가) 없습니다. 먼저 init 을 실행하세요") from None
            ds = bigquery.Dataset(self.dataset)
            ds.location = self.location
            ds = self.client.create_dataset(ds)
        if ds.location.lower() != self.location.lower():
            raise ConfigError(f"BigQuery 데이터세트는 {ds.location} 에 있는데 설정은 {self.location} 입니다")
        signature = json.dumps({"embed_model": model, "dimension": dimension})
        try:
            table = self.client.get_table(self.table)
        except NotFound:
            if not create:
                raise ConfigError(f"BigQuery 테이블 {self.table} 이(가) 없습니다. 먼저 init 을 실행하세요") from None
            F = bigquery.SchemaField
            table = bigquery.Table(self.table, schema=[
                *(F(n, "STRING", "REQUIRED") for n in _STRINGS), *(F(n, "INT64") for n in _INTS),
                F("needs_review", "BOOL"), F("headings", "STRING", "REPEATED"), F("embedding", "FLOAT64", "REPEATED"),
                F("indexed_at", "TIMESTAMP", "REQUIRED"),
            ])
            table.clustering_fields = ["doc_id"]  # 문서 하나를 지울 때 읽는 양을 줄인다
            table.description = signature
            self.client.create_table(table)
            return
        if table.description != signature:
            raise ConfigError(f"BigQuery 테이블 {self.table} 은(는) 다른 모델로 만들어졌습니다: {table.description}")

    def _run(self, sql: str, *params) -> bigquery.table.RowIterator:
        config = bigquery.QueryJobConfig(query_parameters=list(params))
        return self.client.query(sql, job_config=config, location=self.location).result(timeout=600)

    @staticmethod
    def _batches(rows: list[VectorRow]) -> Iterator[str]:
        buf: list[str] = []
        size = 0
        for r in rows:
            line = json.dumps(asdict(r), ensure_ascii=False)
            n = len(line.encode())
            if buf and size + n > _MAX_BYTES:
                yield "[" + ",".join(buf) + "]"
                buf, size = [], 0
            buf.append(line)
            size += n
        if buf:
            yield "[" + ",".join(buf) + "]"

    def write(self, rows: list[VectorRow]) -> None:
        cols = [*_STRINGS, *_INTS, "needs_review", "headings", "embedding", "indexed_at"]
        values = [*(f"JSON_VALUE(r, '$.{n}')" for n in _STRINGS), *(f"CAST(JSON_VALUE(r, '$.{n}') AS INT64)" for n in _INTS),
                  "CAST(JSON_VALUE(r, '$.needs_review') AS BOOL)", "JSON_VALUE_ARRAY(r, '$.headings')",
                  "ARRAY(SELECT CAST(v AS FLOAT64) FROM UNNEST(JSON_VALUE_ARRAY(r, '$.embedding')) AS v WITH OFFSET AS i ORDER BY i)",
                  "CURRENT_TIMESTAMP()"]
        sql = (f"INSERT INTO `{self.table}` ({', '.join(cols)}) "
               f"SELECT {', '.join(values)} FROM UNNEST(JSON_QUERY_ARRAY(@rows, '$')) AS r")
        for payload in self._batches(rows):
            self._run(sql, bigquery.ScalarQueryParameter("rows", "STRING", payload))

    def delete_runs(self, doc_id: str, run_ids: list[str]) -> None:
        self._run(f"DELETE FROM `{self.table}` WHERE doc_id = @doc_id AND run_id IN UNNEST(@run_ids)",
                  bigquery.ScalarQueryParameter("doc_id", "STRING", doc_id),
                  bigquery.ArrayQueryParameter("run_ids", "STRING", run_ids))

    def delete_document(self, doc_id: str) -> None:
        self._run(f"DELETE FROM `{self.table}` WHERE doc_id = @doc_id",
                  bigquery.ScalarQueryParameter("doc_id", "STRING", doc_id))

    def search(self, vector: list[float], limit: int) -> list[Hit]:
        rows = self._run(
            f"""SELECT base.chunk_id, base.doc_id, base.run_id, base.name, base.uri, base.text, base.page_start, distance
                FROM VECTOR_SEARCH(TABLE `{self.table}`, 'embedding', (SELECT @q AS embedding),
                                   top_k => {int(limit)}, distance_type => 'COSINE') ORDER BY distance""",
            bigquery.ArrayQueryParameter("q", "FLOAT64", vector))
        return [Hit(**dict(r.items())) for r in rows]
