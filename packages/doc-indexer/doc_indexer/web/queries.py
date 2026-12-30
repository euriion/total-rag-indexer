"""화면에 보여 줄 조회. 바꾸는 일은 managed.py 와 jobs.py 가 한다."""
from __future__ import annotations

from typing import Any

import psycopg
from psycopg.rows import dict_row

from ..model import nfc

PAGE = 50

_NEEDS_REVIEW = "d.active_run IN (SELECT run_id FROM doc_indexer.runs WHERE index_name=%(ix)s AND review_pages>0)"


class Queries:
    def __init__(self, dsn: str, index: str):
        self.dsn, self.index = dsn, index

    def _all(self, sql: str, **p: Any) -> list[dict[str, Any]]:
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=15) as c:
            return c.execute(sql, {"ix": self.index, **p}).fetchall()

    def _one(self, sql: str, **p: Any) -> dict[str, Any] | None:
        rows = self._all(sql, **p)
        return rows[0] if rows else None

    # -- 현황 --------------------------------------------------------------
    def counts(self) -> dict[str, int]:
        c = {r["status"]: r["n"] for r in self._all(
            "SELECT status, count(*) n FROM doc_indexer.documents WHERE index_name=%(ix)s GROUP BY 1")}
        c["review"] = self._one(f"SELECT count(*) n FROM doc_indexer.documents d WHERE index_name=%(ix)s AND {_NEEDS_REVIEW}")["n"]
        return c

    def scheduler(self) -> dict[str, Any] | None:
        return self._one("SELECT *, extract(epoch FROM now()-seen_at) AS age FROM doc_indexer.scheduler_state WHERE index_name=%(ix)s")

    def processing(self) -> list[dict[str, Any]]:
        return self._all(
            """SELECT d.doc_id, d.name, d.source, r.stage, r.action, r.attempt, r.started_at, r.worker, r.job_id,
                      extract(epoch FROM now()-r.started_at) AS elapsed, d.lease_until<now() AS stuck
               FROM doc_indexer.documents d JOIN doc_indexer.runs r ON r.run_id=d.lease_run
               WHERE d.index_name=%(ix)s AND d.status='processing' ORDER BY r.started_at LIMIT 50""")

    def waiting(self) -> list[dict[str, Any]]:
        """저장소마다 기다리는 문서. later 는 실패한 뒤 재시도 시각을 기다리는 것."""
        return self._all(
            """SELECT source, count(*) n, count(*) FILTER (WHERE next_attempt_at>now()) later
               FROM doc_indexer.documents WHERE index_name=%(ix)s AND status IN ('pending','deleting') GROUP BY 1 ORDER BY 2 DESC""")

    def failures(self, limit: int = 8) -> list[dict[str, Any]]:
        return self._all(
            """SELECT d.doc_id, d.name, d.source, d.last_error, r.error_stage, r.finished_at
               FROM doc_indexer.documents d LEFT JOIN LATERAL (SELECT error_stage, finished_at FROM doc_indexer.runs
                 WHERE index_name=d.index_name AND doc_id=d.doc_id ORDER BY started_at DESC LIMIT 1) r ON true
               WHERE d.index_name=%(ix)s AND d.status='failed' ORDER BY r.finished_at DESC NULLS LAST LIMIT %(n)s""", n=limit)

    def parsers(self) -> list[dict[str, Any]]:
        return self._all(
            """SELECT regexp_replace(r.parser, ' [0-9]+쪽', '', 'g') parser, count(*) docs, sum(r.page_count) pages,
                      sum(r.review_pages) review_pages, avg(r.seconds) seconds, sum(r.chunk_count) chunks
               FROM doc_indexer.documents d JOIN doc_indexer.runs r ON r.run_id=d.active_run
               WHERE d.index_name=%(ix)s GROUP BY 1 ORDER BY 2 DESC""")

    # -- 문서 --------------------------------------------------------------
    def documents(self, status: str, source: str, q: str, page: int) -> tuple[list[dict[str, Any]], int]:
        where, p = self._where(status, source, q)
        rows = self._all(
            f"""SELECT d.*, r.parser, r.seconds, r.review_pages, r.page_count FROM doc_indexer.documents d
                LEFT JOIN doc_indexer.runs r ON r.run_id=d.active_run WHERE {where}
                ORDER BY coalesce(d.indexed_at, d.first_seen_at) DESC, d.name LIMIT {PAGE} OFFSET %(off)s""", off=(page - 1) * PAGE, **p)
        return rows, self._one(f"SELECT count(*) n FROM doc_indexer.documents d WHERE {where}", **p)["n"]

    def document_ids(self, status: str, source: str, q: str) -> list[str]:
        where, p = self._where(status, source, q)
        return [r["doc_id"] for r in self._all(f"SELECT doc_id FROM doc_indexer.documents d WHERE {where}", **p)]

    @staticmethod
    def _where(status: str, source: str, q: str) -> tuple[str, dict[str, Any]]:
        where = ["d.index_name=%(ix)s"]
        if status == "review":
            where.append(_NEEDS_REVIEW)
        else:
            where.append("d.status=%(status)s" if status else "d.status<>'deleted'")
        if source:
            where.append("d.source=%(source)s")
        if q:
            where.append("(d.name ILIKE %(q)s OR normalize(d.key) ILIKE %(q)s)")
        like = "%" + nfc(q).replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "%"
        return " AND ".join(where), {"status": status, "source": source, "q": like}

    def document(self, doc_id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        d = self._one("SELECT * FROM doc_indexer.documents WHERE index_name=%(ix)s AND doc_id=%(id)s", id=doc_id)
        runs = self._all("""SELECT r.*, j.label job_label FROM doc_indexer.runs r LEFT JOIN doc_indexer.jobs j ON j.id=r.job_id
                            WHERE r.index_name=%(ix)s AND doc_id=%(id)s ORDER BY r.started_at DESC LIMIT 30""", id=doc_id) if d else []
        return d, runs

    # -- 저장소 -------------------------------------------------------------
    def source_stats(self) -> dict[str, dict[str, Any]]:
        stats = {r["source"]: r for r in self._all(
            """SELECT source, count(*) FILTER (WHERE status<>'deleted') total, count(*) FILTER (WHERE status='indexed') indexed,
                      count(*) FILTER (WHERE status IN ('pending','processing','deleting')) waiting, count(*) FILTER (WHERE status='failed') failed
               FROM doc_indexer.documents WHERE index_name=%(ix)s GROUP BY 1""")}
        for r in self._all(
                """SELECT DISTINCT ON (s.key) s.key AS source, s.value AS scan, j.id, j.finished_at, j.started_at
                   FROM doc_indexer.jobs j, jsonb_each(j.result->'sources') s
                   WHERE j.index_name=%(ix)s ORDER BY s.key, j.started_at DESC"""):
            stats.setdefault(r["source"], {"total": 0, "indexed": 0, "waiting": 0, "failed": 0}).update(last=r)
        return stats

    # -- 스케줄과 실행 --------------------------------------------------------
    def schedules(self) -> list[dict[str, Any]]:
        return self._all(
            """SELECT s.*, j.id job_id, j.status job_status, j.created_at job_at FROM doc_indexer.schedules s
               LEFT JOIN LATERAL (SELECT id, status, created_at FROM doc_indexer.jobs WHERE schedule_id=s.id
                                  ORDER BY created_at DESC LIMIT 1) j ON true
               WHERE s.index_name=%(ix)s ORDER BY s.enabled DESC, s.next_run_at, s.name""")

    def schedule(self, id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM doc_indexer.schedules WHERE index_name=%(ix)s AND id=%(id)s", id=id)

    def jobs(self, page: int = 1, open_only: bool = False, schedule: int | None = None, limit: int = PAGE) -> list[dict[str, Any]]:
        return self._all(
            """SELECT *, extract(epoch FROM coalesce(finished_at, now())-started_at) AS elapsed FROM doc_indexer.jobs
               WHERE index_name=%(ix)s AND (NOT %(open)s OR status IN ('queued','running')) AND (%(sch)s::bigint IS NULL OR schedule_id=%(sch)s)
               ORDER BY created_at DESC LIMIT %(n)s OFFSET %(off)s""", open=open_only, sch=schedule, n=limit, off=(page - 1) * PAGE)

    def job(self, id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        j = self._one("""SELECT *, extract(epoch FROM coalesce(finished_at, now())-started_at) AS elapsed
                         FROM doc_indexer.jobs WHERE index_name=%(ix)s AND id::text=%(id)s""", id=id)
        runs = self._all(
            """SELECT r.*, d.name, d.source, coalesce(r.seconds, extract(epoch FROM now()-r.started_at)) took
               FROM doc_indexer.runs r JOIN doc_indexer.documents d USING (index_name, doc_id)
               WHERE r.job_id::text=%(id)s ORDER BY r.started_at DESC LIMIT 200""", id=id) if j else []
        return j, runs

    def remaining(self, job: dict[str, Any]) -> int:
        """이 실행이 아직 처리해야 할 문서 수 (지금 처리 중인 것 포함)."""
        return self._one(
            """SELECT count(*) n FROM doc_indexer.documents WHERE index_name=%(ix)s
                 AND (status='processing' OR (status IN ('pending','deleting') AND next_attempt_at<=now()))
                 AND (%(src)s::text[] IS NULL OR source=ANY(%(src)s) OR NOT wanted) AND (%(ids)s::text[] IS NULL OR doc_id=ANY(%(ids)s))""",
            src=job["sources"], ids=job["doc_ids"])["n"]

    def audit(self, page: int) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM doc_indexer.audit WHERE index_name=%(ix)s ORDER BY id DESC LIMIT %(n)s OFFSET %(off)s",
                         n=PAGE, off=(page - 1) * PAGE)
