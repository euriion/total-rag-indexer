"""상태 DB (PostgreSQL). 작업 대기열과 처리 이력을 함께 맡는다.

여러 작업자가 같은 문서를 잡지 않도록 FOR UPDATE SKIP LOCKED 로 고르고, 작업자가 죽는 경우를 위해
시간 제한이 있는 임대(lease)를 준다. 결과를 쓰는 모든 문장은 lease_run 이 자기 것일 때만 적용된다.
"""
from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .config import Config, ConfigError
from .model import SourceObject, nfc


class LeaseLost(Exception):
    """처리 중에 임대가 끝나 다른 작업자가 문서를 이어받았다."""


@dataclass
class Job:
    run_id: str
    doc_id: str
    action: str  # index 또는 delete
    attempt: int
    source: str
    obj: SourceObject
    indexed_config: str | None
    content_sha256: str | None
    has_active: bool


def make_doc_id(index: str, source: str, key: str) -> str:
    return hashlib.sha256("\0".join((index, source, key)).encode()).hexdigest()[:32]


class State:
    def __init__(self, config: Config):
        self.index = config.index
        self.dsn = config.dsn
        self.fingerprint = config.fingerprint
        self.w = config.worker

    @contextmanager
    def _tx(self):
        # 파싱이 오래 걸리는 동안 연결이 끊기므로 묶음마다 새로 연결한다.
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=15) as conn:
            yield conn

    # -- 준비 -------------------------------------------------------------
    def init(self) -> None:
        with self._tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext('doc_indexer.init'))")
            c.execute(files("doc_indexer").joinpath("schema.sql").read_text("utf-8"))

    def bind_index(self, model: str, dimension: int, target: str, create: bool) -> None:
        """이 색인이 다른 모델이나 다른 저장소로 만들어졌으면 멈춘다."""
        with self._tx() as c:
            if create:
                c.execute(
                    "INSERT INTO doc_indexer.indexes (name, embed_model, dimension, store_target) VALUES (%s,%s,%s,%s)"
                    " ON CONFLICT DO NOTHING", (self.index, model, dimension, target))
            try:
                row = c.execute("SELECT * FROM doc_indexer.indexes WHERE name=%s", (self.index,)).fetchone()
            except psycopg.errors.UndefinedTable:
                row = None
        if row is None:
            raise ConfigError(f"색인 '{self.index}' 이(가) 준비되지 않았습니다. 먼저 init 을 실행하세요")
        have = (row["embed_model"], row["dimension"], row["store_target"])
        if have != (model, dimension, target):
            raise ConfigError(
                f"색인 '{self.index}' 은(는) {have} 로 만들어졌는데 설정은 {(model, dimension, target)} 입니다. "
                "모델, 차원, 저장 위치를 바꾸려면 index 이름과 저장 위치를 새로 지어 다시 색인하세요")

    # -- 목록 반영 ----------------------------------------------------------
    @contextmanager
    def scan_lock(self, wait: bool = False):
        with psycopg.connect(self.dsn, autocommit=True, connect_timeout=15) as c:
            if wait:
                c.execute("SELECT pg_advisory_lock(hashtext(%s))", (f"scan:{self.index}",))
            elif not c.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (f"scan:{self.index}",)).fetchone()[0]:
                raise ConfigError("같은 색인의 scan 이 이미 실행 중입니다")
            yield

    def upsert_listed(self, scan: str, source: str, items: Iterable[tuple[SourceObject, bool]]) -> dict[str, int]:
        """저장소에서 본 문서를 기록한다. 새 문서와 바뀐 문서는 대기열에 들어간다."""
        counts = {"new": 0, "queued": 0}
        with self._tx() as c:
            for obj, supported in items:
                p = {
                    "ix": self.index, "id": make_doc_id(self.index, source, obj.key), "src": source, "key": obj.key,
                    "name": obj.name, "uri": obj.uri, "extra": Jsonb(obj.extra), "size": obj.size,
                    "mod": obj.modified_at, "ver": obj.version, "cfg": self.fingerprint, "scan": scan, "ok": supported,
                }
                row = c.execute(_UPSERT, p).fetchone()
                counts["new"] += row["is_new"]
                counts["queued"] += row["status"] == "pending"
        return counts

    def missing(self, scan: str, source: str) -> tuple[int, int]:
        with self._tx() as c:
            r = c.execute(
                "SELECT count(*) FILTER (WHERE last_scan IS DISTINCT FROM %s) AS gone, count(*) AS total"
                " FROM doc_indexer.documents WHERE index_name=%s AND source=%s AND wanted", (scan, self.index, source)
            ).fetchone()
        return r["gone"], r["total"]

    def mark_missing(self, scan: str, source: str) -> int:
        """이번 목록에 없는 문서를 삭제 대상으로 만든다."""
        with self._tx() as c:
            return c.execute(
                """UPDATE doc_indexer.documents SET wanted=false, attempts=0, next_attempt_at=now(),
                     status=CASE WHEN status='processing' THEN status ELSE 'deleting' END
                   WHERE index_name=%s AND source=%s AND wanted AND last_scan IS DISTINCT FROM %s""",
                (self.index, source, scan)).rowcount

    def unknown_sources(self, names: list[str]) -> list[str]:
        with self._tx() as c:
            return [r["source"] for r in c.execute(
                "SELECT DISTINCT source FROM doc_indexer.documents WHERE index_name=%s AND wanted AND NOT source=ANY(%s)",
                (self.index, names))]

    # -- 작업 하나 잡기 -------------------------------------------------------
    def claim(self, worker: str, sources: list[str] | None = None, doc_ids: list[str] | None = None,
              job_id: str | None = None) -> Job | None:
        """sources 를 주면 그 저장소의 문서만 잡는다. 삭제는 저장소 설정이 없어도 할 수 있어 가리지 않는다."""
        while True:
            with self._tx() as c:
                d = c.execute(
                    """SELECT * FROM doc_indexer.documents
                       WHERE index_name=%s AND (wanted_config=%s OR NOT wanted)
                         AND (NOT wanted OR %s::text[] IS NULL OR source=ANY(%s))
                         AND (%s::text[] IS NULL OR doc_id=ANY(%s))
                         AND (NOT wanted OR NOT EXISTS (SELECT 1 FROM doc_indexer.managed_sources m
                                WHERE m.index_name=documents.index_name AND m.name=documents.source AND NOT m.enabled))
                         AND ((status IN ('pending','deleting') AND next_attempt_at<=now())
                              OR (status='processing' AND lease_until<now()))
                       ORDER BY next_attempt_at LIMIT 1 FOR UPDATE SKIP LOCKED""",
                    (self.index, self.fingerprint, sources, sources, doc_ids, doc_ids)).fetchone()
                if d is None:
                    return None
                if d["status"] == "processing":
                    c.execute(
                        """UPDATE doc_indexer.runs SET status='abandoned', finished_at=now(),
                             error='작업자가 응답하지 않아 임대가 끝남' WHERE run_id=%s AND status='running'""",
                        (d["lease_run"],))
                    if d["wanted"] and d["attempts"] >= self.w.max_attempts:
                        c.execute(
                            """UPDATE doc_indexer.documents SET status='failed', lease_run=NULL, lease_until=NULL,
                                 last_error='처리 중에 작업자가 반복해서 중단됨 (메모리 부족 등)'
                               WHERE index_name=%s AND doc_id=%s""", (self.index, d["doc_id"]))
                        continue
                run_id = str(uuid.uuid4())
                action = "index" if d["wanted"] else "delete"
                attempt = d["attempts"] + 1
                c.execute(
                    """UPDATE doc_indexer.documents SET status='processing', attempts=%s, lease_run=%s,
                         lease_until=now()+make_interval(secs=>%s) WHERE index_name=%s AND doc_id=%s""",
                    (attempt, run_id, self.w.lease_seconds, self.index, d["doc_id"]))
                c.execute(
                    """INSERT INTO doc_indexer.runs (run_id, index_name, doc_id, action, status, attempt, worker, version, config, job_id)
                       VALUES (%s,%s,%s,%s,'running',%s,%s,%s,%s,%s)""",
                    (run_id, self.index, d["doc_id"], action, attempt, worker, d["listed_version"], self.fingerprint, job_id))
            obj = SourceObject(d["key"], d["name"], d["listed_version"], d["uri"], d["size"], d["modified_at"], d["extra"])
            return Job(run_id, d["doc_id"], action, attempt, d["source"], obj, d["indexed_config"],
                       d["content_sha256"], d["active_run"] is not None)

    def has_work(self, sources: list[str], doc_ids: list[str] | None = None) -> bool:
        with self._tx() as c:
            return c.execute(
                """SELECT 1 FROM doc_indexer.documents
                   WHERE index_name=%s AND (NOT wanted OR (wanted_config=%s AND source=ANY(%s)))
                     AND (%s::text[] IS NULL OR doc_id=ANY(%s))
                     AND ((status IN ('pending','deleting') AND next_attempt_at<=now()) OR (status='processing' AND lease_until<now()))
                   LIMIT 1""", (self.index, self.fingerprint, sources, doc_ids, doc_ids)).fetchone() is not None

    def heartbeat(self, job: Job) -> bool:
        with self._tx() as c:
            return c.execute(
                """UPDATE doc_indexer.documents SET lease_until=now()+make_interval(secs=>%s)
                   WHERE index_name=%s AND doc_id=%s AND lease_run=%s""",
                (self.w.lease_seconds, self.index, job.doc_id, job.run_id)).rowcount == 1

    def set_stage(self, job: Job, stage: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE doc_indexer.runs SET stage=%s WHERE run_id=%s", (stage, job.run_id))

    # -- 결과 기록 ----------------------------------------------------------
    def _own(self, c: psycopg.Connection, job: Job) -> dict[str, Any]:
        d = c.execute(
            "SELECT * FROM doc_indexer.documents WHERE index_name=%s AND doc_id=%s AND lease_run=%s FOR UPDATE",
            (self.index, job.doc_id, job.run_id)).fetchone()
        if d is None:
            raise LeaseLost(job.run_id)
        return d

    def mark_writing(self, job: Job) -> None:
        """벡터를 쓰기 직전에 남긴다. 중간에 죽어도 어떤 벡터를 지워야 하는지 알 수 있다."""
        with self._tx() as c:
            self._own(c, job)
            c.execute("UPDATE doc_indexer.runs SET has_vectors=true WHERE run_id=%s", (job.run_id,))

    def activate(self, job: Job, sha256: str, chunk_count: int) -> None:
        """새 벡터를 유효한 것으로 바꾼다. 이 뒤에 옛 벡터를 지운다."""
        with self._tx() as c:
            self._own(c, job)
            c.execute(
                """UPDATE doc_indexer.documents SET active_run=%s, content_sha256=%s, indexed_version=%s,
                     indexed_config=%s, chunk_count=%s, indexed_at=now(), last_error=NULL
                   WHERE index_name=%s AND doc_id=%s""",
                (job.run_id, sha256, job.obj.version, self.fingerprint, chunk_count, self.index, job.doc_id))

    def stale_runs(self, job: Job) -> list[str]:
        with self._tx() as c:
            d = self._own(c, job)
            return [str(r["run_id"]) for r in c.execute(
                "SELECT run_id FROM doc_indexer.runs WHERE index_name=%s AND doc_id=%s AND has_vectors"
                " AND run_id IS DISTINCT FROM %s", (self.index, job.doc_id, d["active_run"]))]

    def vectors_removed(self, run_ids: list[str]) -> None:
        with self._tx() as c:
            c.execute("UPDATE doc_indexer.runs SET has_vectors=false WHERE run_id=ANY(%s::uuid[])", (run_ids,))

    def orphans(self) -> list[tuple[str, str]]:
        """끝난 실행 중에서 유효하지 않은 벡터를 남긴 것."""
        with self._tx() as c:
            return [(r["doc_id"], str(r["run_id"])) for r in c.execute(
                """SELECT r.doc_id, r.run_id FROM doc_indexer.runs r JOIN doc_indexer.documents d USING (index_name, doc_id)
                   WHERE r.index_name=%s AND r.has_vectors AND r.status IN ('failed','abandoned')
                     AND r.run_id IS DISTINCT FROM d.active_run""", (self.index,))]

    def is_active(self, job: Job) -> bool:
        with self._tx() as c:
            return c.execute("SELECT 1 FROM doc_indexer.documents WHERE index_name=%s AND doc_id=%s AND active_run=%s",
                             (self.index, job.doc_id, job.run_id)).fetchone() is not None

    def finish(self, job: Job, record: dict[str, Any]) -> str:
        """성공으로 끝낸다. 처리하는 사이에 원본이 바뀌었거나 지워졌으면 바로 다시 대기시킨다."""
        with self._tx() as c:
            d = self._own(c, job)
            if job.action == "delete":
                status = "pending" if d["wanted"] else "deleted"
                c.execute(
                    """UPDATE doc_indexer.documents SET active_run=NULL, content_sha256=NULL, indexed_version=NULL,
                         indexed_config=NULL, chunk_count=NULL, indexed_at=NULL WHERE index_name=%s AND doc_id=%s""",
                    (self.index, job.doc_id))
                c.execute("UPDATE doc_indexer.runs SET has_vectors=false WHERE index_name=%s AND doc_id=%s",
                          (self.index, job.doc_id))
            elif not d["wanted"]:
                status = "deleting"
            elif d["listed_version"] != job.obj.version or d["wanted_config"] != self.fingerprint:
                status = "pending"
            else:
                status = "indexed" if d["chunk_count"] else "empty"
            c.execute(
                """UPDATE doc_indexer.documents SET status=%s, attempts=0, next_attempt_at=now(), lease_run=NULL,
                     lease_until=NULL, last_error=NULL, indexed_version=CASE WHEN %s THEN %s ELSE indexed_version END
                   WHERE index_name=%s AND doc_id=%s""",
                (status, job.action == "index", job.obj.version, self.index, job.doc_id))
            self._close_run(c, job, "succeeded", record)
        return status

    def fail(self, job: Job, record: dict[str, Any], permanent: bool) -> str:
        with self._tx() as c:
            d = self._own(c, job)
            changed = d["listed_version"] != job.obj.version or d["wanted_config"] != self.fingerprint
            attempts, delay = job.attempt, self.w.retry_seconds * 2 ** min(job.attempt - 1, 6)
            if not d["wanted"]:
                status = "deleting"  # 삭제는 될 때까지 포기하지 않는다
                if job.action == "index":
                    attempts, delay = 0, 0
            elif changed or job.action == "delete":
                status, attempts, delay = "pending", 0, 0
            else:
                status = "failed" if permanent or job.attempt >= self.w.max_attempts else "pending"
            c.execute(
                """UPDATE doc_indexer.documents SET status=%s, attempts=%s, next_attempt_at=now()+make_interval(secs=>%s),
                     lease_run=NULL, lease_until=NULL, last_error=%s WHERE index_name=%s AND doc_id=%s""",
                (status, attempts, delay, record.get("error"), self.index, job.doc_id))
            self._close_run(c, job, "failed", record)
        return status

    def abandon(self, job: Job, record: dict[str, Any]) -> None:
        with self._tx() as c:
            self._close_run(c, job, "abandoned", record)

    def _close_run(self, c: psycopg.Connection, job: Job, status: str, record: dict[str, Any]) -> None:
        cols = {k: Jsonb(v) if k in ("step_seconds", "parse_detail", "warnings") and v is not None else v
                for k, v in record.items()}
        sets = "".join(f", {k}=%({k})s" for k in cols)
        c.execute(
            f"UPDATE doc_indexer.runs SET status=%(st)s, finished_at=now(){sets} WHERE run_id=%(rid)s",
            {**cols, "st": status, "rid": job.run_id})

    # -- 조회와 관리 ----------------------------------------------------------
    def requeue(self, status: str | None, pattern: str | None, needs_review: bool = False) -> int:
        """실패한 문서나 이미 색인된 문서를 처음부터 다시 처리하게 한다."""
        with self._tx() as c:
            return c.execute(
                """UPDATE doc_indexer.documents SET status='pending', attempts=0, next_attempt_at=now(),
                     content_sha256=NULL, wanted_config=%(cfg)s
                   WHERE index_name=%(ix)s AND wanted AND status IN ('failed','indexed','empty','pending')
                     AND (%(st)s::text IS NULL OR status=%(st)s) AND (%(pat)s::text IS NULL OR name ILIKE %(pat)s OR normalize(key) ILIKE %(pat)s)
                     AND (NOT %(rev)s OR active_run IN (SELECT run_id FROM doc_indexer.runs WHERE index_name=%(ix)s AND review_pages>0))""",
                {"rev": needs_review, "ix": self.index, "cfg": self.fingerprint, "st": status, "pat": pattern and nfc(pattern)}).rowcount

    def awaiting_retry(self, job_id: str) -> bool:
        """이 실행에서 실패해 재시도를 기다리는 문서가 있는가."""
        with self._tx() as c:
            return c.execute(
                """SELECT 1 FROM doc_indexer.runs r JOIN doc_indexer.documents d USING (index_name, doc_id)
                   WHERE r.job_id=%s AND r.status='failed' AND d.status IN ('pending','deleting') AND d.attempts>0 LIMIT 1""",
                (job_id,)).fetchone() is not None

    def adopt(self, doc_ids: list[str]) -> None:
        """다시 처리하기로 한 문서에 지금 설정을 적용한다."""
        with self._tx() as c:
            c.execute("UPDATE doc_indexer.documents SET wanted_config=%s WHERE index_name=%s AND doc_id=ANY(%s) AND status='pending'",
                      (self.fingerprint, self.index, doc_ids))

    def summary(self) -> dict[str, Any]:
        with self._tx() as c:
            by_status = {r["status"]: r["n"] for r in c.execute(
                "SELECT status, count(*) n FROM doc_indexer.documents WHERE index_name=%s GROUP BY 1 ORDER BY 1", (self.index,))}
            other = c.execute(
                "SELECT count(*) n FROM doc_indexer.documents WHERE index_name=%s AND wanted AND wanted_config<>%s"
                " AND status IN ('pending','processing')", (self.index, self.fingerprint)).fetchone()["n"]
            parsers = list(c.execute(
                """SELECT regexp_replace(r.parser, ' [0-9]+쪽', '', 'g') parser, count(*) docs, sum(r.page_count) pages,
                          sum(r.review_pages) review_pages, round(avg(r.seconds)::numeric,1) avg_seconds
                   FROM doc_indexer.documents d JOIN doc_indexer.runs r ON r.run_id=d.active_run
                   WHERE d.index_name=%s GROUP BY 1 ORDER BY 2 DESC""", (self.index,)))
            failed = list(c.execute(
                "SELECT source, name, last_error FROM doc_indexer.documents WHERE index_name=%s AND status='failed'"
                " ORDER BY name LIMIT 50", (self.index,)))
        return {"status": by_status, "other_config": other, "parsers": parsers, "failed": failed}

    def history(self, pattern: str | None, limit: int) -> list[dict[str, Any]]:
        with self._tx() as c:
            return list(c.execute(
                """SELECT d.source, d.name, r.* FROM doc_indexer.runs r JOIN doc_indexer.documents d USING (index_name, doc_id)
                   WHERE r.index_name=%(ix)s AND (%(p)s::text IS NULL OR d.name ILIKE %(p)s OR normalize(d.key) ILIKE %(p)s)
                   ORDER BY r.started_at DESC LIMIT %(n)s""", {"ix": self.index, "p": pattern and nfc(pattern), "n": limit}))

    def active(self, run_ids: list[str]) -> set[str]:
        with self._tx() as c:
            return {str(r["active_run"]) for r in c.execute(
                "SELECT active_run FROM doc_indexer.documents WHERE index_name=%s AND wanted AND active_run=ANY(%s::uuid[])",
                (self.index, run_ids))}


_UPSERT = """
INSERT INTO doc_indexer.documents AS d
  (index_name, doc_id, source, key, name, uri, extra, size, modified_at, status, listed_version, wanted_config, last_scan)
VALUES (%(ix)s, %(id)s, %(src)s, %(key)s, %(name)s, %(uri)s, %(extra)s, %(size)s, %(mod)s,
        CASE WHEN %(ok)s THEN 'pending' ELSE 'unsupported' END, %(ver)s, %(cfg)s, %(scan)s)
ON CONFLICT (index_name, doc_id) DO UPDATE SET
  name=excluded.name, uri=excluded.uri, extra=excluded.extra, size=excluded.size, modified_at=excluded.modified_at,
  listed_version=excluded.listed_version, wanted_config=excluded.wanted_config, last_scan=excluded.last_scan,
  wanted=%(ok)s OR (d.active_run IS NULL AND d.status<>'processing'),
  status=CASE
    WHEN d.status='processing' THEN 'processing'
    WHEN NOT %(ok)s THEN CASE WHEN d.active_run IS NULL THEN 'unsupported' ELSE 'deleting' END
    WHEN d.status IN ('indexed','empty') AND d.indexed_version=excluded.listed_version
         AND d.indexed_config=excluded.wanted_config THEN d.status
    WHEN d.status='failed' AND d.listed_version=excluded.listed_version
         AND d.wanted_config=excluded.wanted_config THEN 'failed'
    ELSE 'pending' END,
  attempts=CASE WHEN d.status='processing' OR (d.status IN ('pending','failed') AND d.listed_version=excluded.listed_version
         AND d.wanted_config=excluded.wanted_config) THEN d.attempts ELSE 0 END,
  next_attempt_at=CASE WHEN d.status IN ('pending','processing') AND d.listed_version=excluded.listed_version
         AND d.wanted_config=excluded.wanted_config THEN d.next_attempt_at ELSE now() END
RETURNING status, (xmax = 0) AS is_new
"""
