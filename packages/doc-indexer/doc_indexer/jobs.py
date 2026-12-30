"""스케줄과 실행. 스케줄러는 때가 된 스케줄을 실행(jobs)으로 만들고, 실행마다 별도 프로세스를 띄워 처리한다.

언제 무엇을 돌릴지는 모두 상태 DB 에 있으므로 스케줄러가 꺼져 있던 동안의 일은 켜질 때 한 번 돌린다.
프로세스를 나누는 이유는, 파서가 멈추거나 메모리가 모자라 죽어도 스케줄러는 살아 있어야 하기 때문이다.
"""
from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .config import Config, ConfigError, load_config
from .managed import InputError, audit, with_managed
from .parsing import DocumentParser
from .pipeline import ServiceDown, Worker, prepare, scan
from .state import State

log = logging.getLogger("doc_indexer")

LEASE = 120  # 초. 실행 프로세스가 이만큼 소식이 없으면 죽은 것으로 본다
MAX_STALLS = 5


def next_run(cron: str, tz: str, after: datetime | None = None) -> datetime:
    from cronsim import CronSim, CronSimError

    if len(cron.split()) != 5:
        raise InputError("cron", "cron 은 '분 시 일 월 요일' 다섯 칸입니다")
    try:
        zone = ZoneInfo(tz)
    except (KeyError, ValueError, OSError) as e:
        raise InputError("timezone", f"모르는 시간대입니다: {tz}") from e
    try:
        return next(CronSim(cron, (after or datetime.now(timezone.utc)).astimezone(zone))).astimezone(timezone.utc)
    except (CronSimError, StopIteration) as e:
        raise InputError("cron", "cron 을 읽을 수 없거나 실행될 때가 없습니다") from e


class Jobs:
    def __init__(self, dsn: str, index: str):
        self.dsn, self.index = dsn, index

    def _tx(self) -> psycopg.Connection:
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=15)

    # -- 스케줄 -------------------------------------------------------------
    def save_schedule(self, id: int | None, name: str, sources: list[str] | None, cron: str, tz: str, actor: str) -> int:
        if not name.strip():
            raise InputError("name", "이름을 적으세요")
        if sources is not None and not sources:
            raise InputError("sources", "저장소를 하나 이상 고르세요")
        at = next_run(cron, tz)
        with self._tx() as c:
            if id is None:
                id = c.execute(
                    """INSERT INTO doc_indexer.schedules (index_name, name, sources, cron, timezone, next_run_at, updated_by)
                       VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (self.index, name.strip(), sources, cron, tz, at, actor)).fetchone()["id"]
                audit(c, self.index, actor, "스케줄 추가", name, f"{cron} ({tz})")
            else:
                c.execute(
                    """UPDATE doc_indexer.schedules SET name=%s, sources=%s, cron=%s, timezone=%s, updated_by=%s, updated_at=now(),
                         next_run_at=CASE WHEN enabled THEN %s::timestamptz END WHERE index_name=%s AND id=%s""",
                    (name.strip(), sources, cron, tz, actor, at, self.index, id))
                audit(c, self.index, actor, "스케줄 수정", name, f"{cron} ({tz})")
        return id

    def set_schedule_enabled(self, id: int, enabled: bool, actor: str) -> None:
        with self._tx() as c:
            s = c.execute("SELECT * FROM doc_indexer.schedules WHERE index_name=%s AND id=%s FOR UPDATE", (self.index, id)).fetchone()
            if s is None or s["enabled"] == enabled:
                return
            if enabled and s["sources"] == []:
                raise ConfigError("대상 저장소가 모두 지워진 스케줄입니다. 저장소를 고른 뒤 켜세요")
            # 멈춘 동안 지나간 시각은 돌리지 않는다.
            c.execute("UPDATE doc_indexer.schedules SET enabled=%s, next_run_at=%s, updated_at=now(), updated_by=%s WHERE id=%s",
                      (enabled, next_run(s["cron"], s["timezone"]) if enabled else None, actor, id))
            audit(c, self.index, actor, "스케줄 다시 켬" if enabled else "스케줄 멈춤", s["name"])

    def delete_schedule(self, id: int, actor: str) -> None:
        with self._tx() as c:
            if s := c.execute("DELETE FROM doc_indexer.schedules WHERE index_name=%s AND id=%s RETURNING name", (self.index, id)).fetchone():
                audit(c, self.index, actor, "스케줄 삭제", s["name"])

    def fire_due(self) -> int:
        """때가 된 스케줄을 실행으로 만든다. 여러 번 놓쳤어도 한 번만 돌린다."""
        n = 0
        with self._tx() as c:
            for s in c.execute("SELECT * FROM doc_indexer.schedules WHERE index_name=%s AND enabled AND next_run_at<=now()"
                               " ORDER BY next_run_at FOR UPDATE SKIP LOCKED", (self.index,)).fetchall():
                busy = c.execute("SELECT 1 FROM doc_indexer.jobs WHERE schedule_id=%s AND status IN ('queued','running')", (s["id"],)).fetchone()
                self._insert(c, "run", "schedule", s["name"], s["sources"], "스케줄러", schedule_id=s["id"],
                             skipped="앞 실행이 아직 끝나지 않아 건너뜀" if busy else None)
                try:
                    at = next_run(s["cron"], s["timezone"])
                except InputError as e:
                    log.error("스케줄 '%s' 을(를) 멈춥니다: %s", s["name"], e)
                    at = None
                c.execute("UPDATE doc_indexer.schedules SET last_run_at=now(), next_run_at=%s, enabled=%s WHERE id=%s", (at, at is not None, s["id"]))
                n += not busy
        return n

    # -- 실행 만들기 ----------------------------------------------------------
    def _insert(self, c: psycopg.Connection, kind: str, trigger: str, label: str, sources: list[str] | None, by: str, *,
                schedule_id: int | None = None, doc_ids: list[str] | None = None, allow_mass_delete: bool = False,
                skipped: str | None = None) -> str:
        id = str(uuid.uuid4())
        c.execute(
            """INSERT INTO doc_indexer.jobs (id, index_name, kind, trigger, schedule_id, label, sources, doc_ids, allow_mass_delete,
                 requested_by, status, error, finished_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN now() END)""",
            (id, self.index, kind, trigger, schedule_id, label, sources, doc_ids, allow_mass_delete, by,
             "skipped" if skipped else "queued", skipped, bool(skipped)))
        return id

    def start(self, label: str, sources: list[str] | None, actor: str, allow_mass_delete: bool = False, kind: str = "run") -> str:
        """같은 일이 이미 줄 서 있으면 새로 만들지 않고 그것을 돌려준다."""
        with self._tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"jobs:{self.index}",))
            same = c.execute(
                """SELECT id FROM doc_indexer.jobs WHERE index_name=%s AND status='queued' AND kind=%s AND doc_ids IS NULL
                     AND sources IS NOT DISTINCT FROM %s::text[] AND allow_mass_delete=%s""",
                (self.index, kind, sources, allow_mass_delete)).fetchone()
            if same:
                return str(same["id"])
            id = self._insert(c, kind, "manual", label, sources, actor, allow_mass_delete=allow_mass_delete)
            audit(c, self.index, actor, "대량 삭제 허용 실행" if allow_mass_delete else "지금 실행", label)
        return id

    def reprocess(self, doc_ids: list[str], actor: str) -> tuple[int, str | None]:
        """고른 문서를 처음부터 다시 처리한다."""
        with self._tx() as c:
            rows = c.execute(
                """UPDATE doc_indexer.documents SET status='pending', attempts=0, next_attempt_at=now(), content_sha256=NULL
                   WHERE index_name=%s AND doc_id=ANY(%s) AND wanted AND status IN ('failed','indexed','empty','pending')
                   RETURNING doc_id, name""", (self.index, doc_ids)).fetchall()
            if not rows:
                return 0, None
            label = f"{rows[0]['name']} 다시 처리" if len(rows) == 1 else f"문서 {len(rows)}개 다시 처리"
            id = self._insert(c, "work", "manual", label, None, actor, doc_ids=[r["doc_id"] for r in rows])
            audit(c, self.index, actor, "문서 다시 처리", label)
        return len(rows), id

    def add_retries(self, fingerprint: str, sources: list[str]) -> bool:
        """재시도할 때가 된 문서가 있고 쉬는 중이면 실행을 만든다. 취소한 실행이 남긴 문서는 건드리지 않는다."""
        with self._tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"jobs:{self.index}",))
            due = c.execute(
                """SELECT 1 FROM doc_indexer.documents WHERE index_name=%(ix)s AND attempts>0
                     AND (NOT wanted OR (wanted_config=%(cfg)s AND source=ANY(%(src)s)))
                     AND ((status IN ('pending','deleting') AND next_attempt_at<=now()) OR (status='processing' AND lease_until<now()))
                     AND NOT EXISTS (SELECT 1 FROM doc_indexer.jobs WHERE index_name=%(ix)s AND status IN ('queued','running'))
                   LIMIT 1""", {"ix": self.index, "cfg": fingerprint, "src": sources}).fetchone()
            if due:
                self._insert(c, "work", "retry", "실패한 문서 재시도", None, "스케줄러")
        return due is not None

    def cancel(self, id: str, actor: str) -> None:
        with self._tx() as c:
            j = c.execute(
                """UPDATE doc_indexer.jobs SET cancel_requested=true,
                     finished_at=CASE WHEN status='queued' THEN now() END, status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END
                   WHERE index_name=%s AND id=%s AND status IN ('queued','running') RETURNING label""", (self.index, id)).fetchone()
            if j:
                audit(c, self.index, actor, "실행 취소", j["label"])

    # -- 실행 맡기 ------------------------------------------------------------
    def beat(self, worker: str, mode: str) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO doc_indexer.scheduler_state (index_name, seen_at, worker, mode) VALUES (%s, now(), %s, %s)
                   ON CONFLICT (index_name) DO UPDATE SET seen_at=now(), worker=excluded.worker, mode=excluded.mode""", (self.index, worker, mode))

    def claim(self, worker: str) -> str | None:
        with self._tx() as c:
            r = c.execute(
                """UPDATE doc_indexer.jobs SET status='running', worker=%s, claimed_at=now(), started_at=coalesce(started_at, now()),
                     lease_until=now()+make_interval(secs=>%s)
                   WHERE id=(SELECT id FROM doc_indexer.jobs WHERE index_name=%s AND status='queued'
                             ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING id""", (worker, LEASE, self.index)).fetchone()
        return str(r["id"]) if r else None

    def interrupted(self, id: str | None = None, worker: str | None = None) -> None:
        """죽은 실행을 다시 줄 세운다. id 가 없으면 소식이 끊긴 실행을 모두 찾는다.

        문서를 하나도 끝내지 못하고 거듭 죽으면 포기한다. 하나라도 끝냈다면 남은 문서가 줄고 있으므로 계속 잇는다.
        """
        with self._tx() as c:
            rows = c.execute(
                """SELECT *, EXISTS (SELECT 1 FROM doc_indexer.runs r JOIN doc_indexer.documents d USING (index_name, doc_id)
                                     WHERE r.job_id=jobs.id AND r.finished_at>=jobs.claimed_at
                                       AND (r.status IN ('succeeded','failed') OR d.status='failed')) AS progressed
                   FROM doc_indexer.jobs WHERE index_name=%(ix)s AND status='running'
                     AND CASE WHEN %(id)s::uuid IS NULL THEN lease_until<now() ELSE id=%(id)s::uuid AND worker=%(w)s END
                   FOR UPDATE SKIP LOCKED""", {"ix": self.index, "id": id, "w": worker}).fetchall()
            for j in rows:
                stalls = 0 if j["progressed"] else j["stalls"] + 1
                status = "cancelled" if j["cancel_requested"] else "failed" if stalls >= MAX_STALLS else "queued"
                c.execute(
                    """UPDATE doc_indexer.jobs SET status=%s, stalls=%s, restarts=restarts+1, worker=NULL, lease_until=NULL,
                         error=%s, finished_at=CASE WHEN %s THEN NULL ELSE now() END WHERE id=%s""",
                    (status, stalls, "실행 프로세스가 반복해서 중단됨 (메모리 부족 등)" if status == "failed" else None, status == "queued", j["id"]))
                log.warning("실행 '%s' 이(가) 중단됨: %s", j["label"], status)


# -- 실행 하나 (별도 프로세스) ------------------------------------------------------
class _Running:
    """실행하는 동안 임대를 늘리고 중간 결과를 남긴다. 다른 곳에 넘어갔으면 프로세스를 끝낸다."""

    def __init__(self, config: Config, id: str, worker: str):
        self.dsn, self.id, self.worker = config.dsn, id, worker
        self.result: dict[str, Any] = {"sources": {}, "outcomes": {}}
        self.base: dict[str, int] = {}
        self.error: str | None = None
        self.cancelled = False
        self._stop = threading.Event()

    def __enter__(self) -> _Running:
        threading.Thread(target=self._run, daemon=True).start()
        return self

    def __exit__(self, *_) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(LEASE / 6):
            try:
                self.save()
            except psycopg.Error as e:
                log.warning("실행 임대 연장 실패: %s", type(e).__name__)

    def save(self, status: str | None = None) -> None:
        if status:
            self._stop.set()  # 끝맺은 뒤에 임대 연장이 끼어들지 않게 한다
        with psycopg.connect(self.dsn, connect_timeout=15) as c:
            r = c.execute(
                """UPDATE doc_indexer.jobs SET lease_until=now()+make_interval(secs=>%s), result=%s,
                     status=coalesce(%s, status), error=%s, finished_at=CASE WHEN %s::text IS NULL THEN NULL ELSE now() END
                   WHERE id=%s AND worker=%s AND status='running' RETURNING cancel_requested""",
                (LEASE, Jsonb(self.result), status, self.error, status, self.id, self.worker)).fetchone()
        if r is None and not self._stop.is_set():
            log.error("다른 실행기가 이어받아 끝냅니다")
            os._exit(3)
        self.cancelled = bool(r and r[0])

    def between(self, counts: dict[str, int]) -> bool:
        # 이어서 하는 실행이면 앞에서 센 것에 더한다.
        self.result["outcomes"] = {k: self.base.get(k, 0) + counts.get(k, 0) for k in {**self.base, **counts}}
        self.save()
        return not self.cancelled


def execute(config: Config, id: str, worker: str) -> int:
    """claim 으로 맡은 실행을 끝까지 처리한다."""
    with psycopg.connect(config.dsn, row_factory=dict_row, connect_timeout=15) as c:
        job = c.execute("SELECT * FROM doc_indexer.jobs WHERE id=%s AND worker=%s AND status='running'", (id, worker)).fetchone()
    if job is None:
        raise ConfigError("맡은 실행이 아닙니다")
    with _Running(config, id, worker) as run:
        run.base = dict(job["result"].get("outcomes") or {})
        run.result = {"sources": job["result"].get("sources") or {}, "outcomes": dict(run.base)}
        status, store = "succeeded", None
        try:
            config = with_managed(config)
            state = State(config)
            names = [s.name for s in config.sources if job["sources"] is None or s.name in job["sources"]]
            if job["kind"] == "run":
                r = scan(config, state, job["allow_mass_delete"], only=names, wait=True)
                run.result["sources"] = r.sources
                bad = [n for n, s in r.sources.items() if s.get("error") or s.get("blocked")]
                if not names:
                    status, run.error = "warning", "켜져 있는 저장소가 없습니다"
                elif bad:
                    status = "failed" if len(bad) == len(names) else "warning"
                    run.error = "; ".join(f"{n}: {r.sources[n].get('error') or '목록에서 사라진 문서가 많아 지우지 않음'}" for n in bad)
            if job["doc_ids"]:
                state.adopt(job["doc_ids"])
            run.save()
            if not run.cancelled and state.has_work(names, job["doc_ids"]):
                state, embedder, store = prepare(config, create=False)  # 할 일이 있을 때만 모델을 읽는다
                counts = Worker(config, state, DocumentParser(config.parser), embedder, store, job_id=id).run(
                    sources=names, doc_ids=job["doc_ids"], between=run.between)
                run.between(counts)
            if run.cancelled:
                status = "cancelled"
            elif status == "succeeded" and (run.result["outcomes"].get("failed") or state.awaiting_retry(id)):
                status = "warning"
        except (ConfigError, ServiceDown) as e:
            status, run.error = "failed", config.redact(str(e))
        except Exception as e:
            log.exception("실행 실패")
            status, run.error = "failed", config.redact(f"{type(e).__name__}: {e}")[:2000]
        finally:
            if close := getattr(store, "close", None):
                close()
        run.save(status)
    return 0 if status in ("succeeded", "warning", "cancelled") else 1


# -- 스케줄러 -------------------------------------------------------------------
@dataclass
class Scheduler:
    """때가 된 스케줄을 실행으로 만들고 줄 선 실행을 돌린다. 여러 개를 띄워도 같은 일을 두 번 하지 않는다."""
    config_path: str
    mode: str = "loop"  # tick 이면 할 일이 없을 때 끝난다

    def __post_init__(self) -> None:
        self.config = load_config(self.config_path)
        self.jobs = Jobs(self.config.dsn, self.config.index)
        self.host = f"{os.environ.get('CLOUD_RUN_EXECUTION', socket.gethostname())}:{os.getpid()}"
        self.children: dict[str, subprocess.Popen] = {}
        self.claims: dict[str, str] = {}
        self.stop = threading.Event()

    def step(self) -> None:
        for id, p in list(self.children.items()):
            if p.poll() is not None:
                del self.children[id]
                self.jobs.interrupted(id, self.claims.pop(id))  # 스스로 끝맺었으면 아무 일도 하지 않는다
        self.jobs.beat(self.host, self.mode)
        self.jobs.interrupted()
        self.jobs.fire_due()
        merged = with_managed(self.config)
        self.jobs.add_retries(merged.fingerprint, [s.name for s in merged.sources])
        while len(self.children) < self.config.scheduler.concurrency and not self.stop.is_set():
            claim = f"{self.host}/{uuid.uuid4().hex[:8]}"
            if (id := self.jobs.claim(claim)) is None:
                break
            self.claims[id] = claim
            self.children[id] = subprocess.Popen(
                [sys.executable, "-m", "doc_indexer", "-c", str(self.config_path), "run-job", id, "--worker", claim])

    def run(self) -> None:
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, lambda *_: self.stop.set())
        while not self.stop.is_set():
            try:
                self.step()
            except psycopg.OperationalError as e:
                if self.mode == "tick" and not self.children:
                    raise
                log.error("상태 DB 에 접속하지 못해 다시 시도합니다: %s", type(e).__name__)
            if self.mode == "tick" and not self.children:
                break
            self.stop.wait(1 if self.mode == "tick" else self.config.scheduler.poll_seconds)
        for p in self.children.values():
            p.terminate()
        for id, p in self.children.items():
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            self.jobs.interrupted(id, self.claims.pop(id))
