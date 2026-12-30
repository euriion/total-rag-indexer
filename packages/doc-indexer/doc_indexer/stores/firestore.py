"""Firestore 벡터 검색. 차원은 2048 까지."""
from __future__ import annotations

from dataclasses import asdict

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google.cloud.firestore_v1.base_vector_query import DistanceMeasure
from google.cloud.firestore_v1.vector import Vector

from ..config import ConfigError
from ..model import Hit, VectorRow


class FirestoreStore:
    def __init__(self, project: str, collection: str, location: str, database: str = "(default)", client=None):
        """location 은 데이터베이스가 있어야 할 리전. 실제 위치와 다르면 멈춘다."""
        self.project, self.database, self.location, self.collection = project, database, location, collection
        self.client = client or firestore.Client(project=project, database=database)
        self.col = self.client.collection(collection)
        self.target = f"firestore:{project}/{database}/{collection}"
        self.destination = f"Google Cloud {location} (Firestore {project}/{database})"

    def ensure(self, model: str, dimension: int, create: bool) -> None:
        if dimension > 2048:
            raise ConfigError(f"Firestore 는 2048차원까지 담을 수 있습니다 (설정: {dimension})")
        if not self.client._emulator_host:
            from google.cloud.firestore_admin_v1 import FirestoreAdminClient

            db = FirestoreAdminClient().get_database(name=f"projects/{self.project}/databases/{self.database}")
            if db.location_id != self.location:
                raise ConfigError(f"Firestore 데이터베이스는 {db.location_id} 에 있는데 설정은 {self.location} 입니다")
        meta = self.client.collection(f"{self.collection}__meta").document("embedding")
        want = {"embed_model": model, "dimension": dimension}
        snap = meta.get()
        if not snap.exists:
            if not create:
                raise ConfigError(f"Firestore 의 {self.collection} 이(가) 준비되지 않았습니다. 먼저 init 을 실행하세요")
            meta.set(want)
            print("검색하려면 벡터 색인이 필요합니다. 한 번만 실행하세요:\n"
                  f"  gcloud firestore indexes composite create --project={self.project} --database='{self.database}' "
                  f"--collection-group={self.collection} --query-scope=COLLECTION "
                  f"--field-config=field-path=embedding,vector-config='{{\"dimension\":\"{dimension}\",\"flat\":\"{{}}\"}}'")
        elif snap.to_dict() != want:
            raise ConfigError(f"Firestore 의 {self.collection} 은(는) 다른 모델로 만들어졌습니다: {snap.to_dict()}")

    def write(self, rows: list[VectorRow]) -> None:
        for i in range(0, len(rows), 100):
            batch = self.client.batch()
            for r in rows[i:i + 100]:
                batch.set(self.col.document(r.chunk_id), {**asdict(r), "embedding": Vector(r.embedding)})
            batch.commit()

    def _delete(self, query) -> None:
        while refs := [s.reference for s in query.select([]).limit(300).stream()]:
            batch = self.client.batch()
            for ref in refs:
                batch.delete(ref)
            batch.commit()

    def delete_runs(self, doc_id: str, run_ids: list[str]) -> None:
        for run_id in run_ids:
            self._delete(self.col.where(filter=FieldFilter("run_id", "==", run_id)))

    def delete_document(self, doc_id: str) -> None:
        self._delete(self.col.where(filter=FieldFilter("doc_id", "==", doc_id)))

    def search(self, vector: list[float], limit: int) -> list[Hit]:
        q = self.col.find_nearest(vector_field="embedding", query_vector=Vector(vector), limit=min(limit, 1000),
                                  distance_measure=DistanceMeasure.COSINE, distance_result_field="_distance")
        return [Hit(d["chunk_id"], d["doc_id"], d["run_id"], d["name"], d["uri"], d["text"], d["page_start"], d["_distance"])
                for d in (s.to_dict() for s in q.stream())]
