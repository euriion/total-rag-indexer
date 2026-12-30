"""scan: 저장소 목록을 상태 DB 에 반영한다. Worker: 대기 중인 문서를 하나씩 끝까지 처리한다."""
from __future__ import annotations

import hashlib
import logging
import os
import socket
import tempfile
import threading
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from time import monotonic, perf_counter
from typing import Any

from .config import SUPPORTED_EXT, Config, ConfigError, SourceConfig
from .model import Embedder, Hit, PermanentError, Source, SourceObject, VectorRow, VectorStore, nfc
from .parsing import DocumentParser
from .state import Job, LeaseLost, State

log = logging.getLogger("doc_indexer")


# -- scan ----------------------------------------------------------------------
@dataclass
class ScanResult:
    listed: int = 0
    new: int = 0
    queued: int = 0  # 이번 목록에서 처리를 기다리는 문서 (새 문서, 바뀐 문서, 아직 처리하지 못한 문서)
    deleted: int = 0
    errors: list[str] = field(default_factory=list)
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)  # 저장소마다 listed, new, queued, deleted, error, blocked


def _selected(cfg: SourceConfig, obj: SourceObject) -> bool:
    base = PurePosixPath(obj.name).name
    if base.startswith(("~$", ".")):  # Office 잠금 파일과 숨김 파일
        return False
    hit = lambda pats: any(fnmatch(nfc(obj.key), nfc(p)) or fnmatch(nfc(obj.name), nfc(p)) for p in pats)  # noqa: E731
    return (not cfg.include or hit(cfg.include)) and not hit(cfg.exclude)


def scan(config: Config, state: State, allow_mass_delete: bool = False,
         sources: dict[str, Source] | None = None, only: list[str] | None = None, wait: bool = False) -> ScanResult:
    result = ScanResult()
    with state.scan_lock(wait):
        for sc in config.sources:
            if only is not None and sc.name not in only:
                continue
            before = (result.listed, result.new, result.queued)
            info = result.sources[sc.name] = {"deleted": 0}

            def tally() -> None:
                info.update(zip(("listed", "new", "queued"),
                                (a - b for a, b in zip((result.listed, result.new, result.queued), before))))
            scan_id = str(uuid.uuid4())
            try:
                source = (sources or {}).get(sc.name) or sc.build()
                batch: list[tuple[SourceObject, bool]] = []
                for obj in source.list():
                    if _selected(sc, obj):
                        batch.append((replace(obj, name=nfc(obj.name)), PurePosixPath(obj.name).suffix.lower() in SUPPORTED_EXT))
                    if len(batch) >= 500:
                        _flush(state, scan_id, sc.name, batch, result)
                        batch = []
                _flush(state, scan_id, sc.name, batch, result)
            except Exception as e:  # 한 저장소의 장애가 다른 저장소를 막지 않게 한다. 이때 삭제 판정은 하지 않는다
                result.errors.append(config.redact(f"{sc.name}: {type(e).__name__}: {e}"))
                log.error("목록 읽기 실패 %s", result.errors[-1])
                tally()
                info["error"] = result.errors[-1].removeprefix(f"{sc.name}: ")
                continue
            tally()
            gone, total = state.missing(scan_id, sc.name)
            if gone > 10 and gone * 2 > total and not allow_mass_delete:
                result.errors.append(
                    f"{sc.name}: 문서 {total}개 중 {gone}개가 목록에서 사라졌습니다. 경로나 권한이 바뀐 것일 수 있어 "
                    "지우지 않았습니다. 맞다면 --allow-mass-delete 로 다시 실행하세요")
                log.error(result.errors[-1])
                info["blocked"] = {"gone": gone, "total": total}
                continue
            info["deleted"] = state.mark_missing(scan_id, sc.name)
            result.deleted += info["deleted"]
        for name in state.unknown_sources([s.name for s in config.sources] + config.disabled):
            log.warning("설정에 없는 저장소 '%s' 의 문서가 색인에 남아 있습니다", name)
    return result


def _flush(state: State, scan_id: str, name: str, batch: list, result: ScanResult) -> None:
    if batch:
        n = state.upsert_listed(scan_id, name, batch)
        result.listed += len(batch)
        result.new += n["new"]
        result.queued += n["queued"]


# -- worker --------------------------------------------------------------------
class ServiceDown(Exception):
    """임베딩이나 저장 서비스가 계속 실패해 작업자를 멈춘다."""


class _Lease:
    """처리하는 동안 임대를 늘린다. 제한 시간을 넘기면 실패로 남기고 프로세스를 끝낸다."""

    def __init__(self, state: State, job: Job, on_timeout):
        self.state, self.job, self.on_timeout = state, job, on_timeout
        self.lost = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join(timeout=30)

    def _run(self) -> None:
        w = self.state.w
        start = last_ok = monotonic()
        while not self._stop.wait(min(w.lease_seconds / 3, w.max_document_seconds)):
            if monotonic() - start >= w.max_document_seconds:
                self.on_timeout()
                return
            try:
                self.lost = not self.state.heartbeat(self.job)
                last_ok = monotonic()
            except Exception as e:
                log.warning("임대 연장 실패: %s", type(e).__name__)
                self.lost = monotonic() - last_ok > w.lease_seconds
            if self.lost:
                return

    def check(self) -> None:
        if self.lost:
            raise LeaseLost(self.job.run_id)


class Worker:
    def __init__(self, config: Config, state: State, parser: DocumentParser, embedder: Embedder, store: VectorStore,
                 sources: dict[str, Source] | None = None, job_id: str | None = None):
        self.job_id = job_id
        self.config, self.state, self.parser, self.embedder, self.store = config, state, parser, embedder, store
        self.name = f"{os.environ.get('CLOUD_RUN_EXECUTION', socket.gethostname())}:{os.getpid()}"
        self._sources: dict[str, Source] = dict(sources or {})
        self._service_failures = 0

    def source(self, name: str) -> Source:
        if name not in self._sources:
            cfg = next((s for s in self.config.sources if s.name == name), None)
            if cfg is None:
                raise PermanentError(f"설정에 저장소 '{name}' 이(가) 없습니다")
            self._sources[name] = cfg.build()
        return self._sources[name]

    def run(self, limit: int | None = None, sources: list[str] | None = None, doc_ids: list[str] | None = None,
            between: Callable[[dict[str, int]], bool] | None = None) -> dict[str, int]:
        """대기 중인 문서가 없을 때까지 처리한다. 재시도 시간이 안 된 문서는 다음 실행으로 넘긴다.

        between 은 문서 하나를 시작하기 전마다 부르고, False 를 돌려주면 멈춘다."""
        self.sweep()
        counts: dict[str, int] = {}
        done = 0
        while limit is None or done < limit:
            if between and not between(counts):
                break
            job = self.state.claim(self.name, sources, doc_ids, self.job_id)
            if job is None:
                break
            outcome = self.process(job)
            counts[outcome] = counts.get(outcome, 0) + 1
            done += 1
        return counts

    def sweep(self) -> None:
        """실패하거나 중단된 실행이 벡터 저장소에 남긴 것을 지운다."""
        for doc_id, run_id in self.state.orphans():
            self.store.delete_runs(doc_id, [run_id])
            self.state.vectors_removed([run_id])

    def process(self, job: Job) -> str:
        started = perf_counter()
        steps: dict[str, float] = {}
        record: dict[str, Any] = {"step_seconds": steps}
        stage = "start"

        @contextmanager
        def step(name: str):
            nonlocal stage
            stage = name
            try:
                self.state.set_stage(job, name)
            except Exception as e:  # 화면에 보여 주는 값일 뿐이라 실패해도 처리는 계속한다
                log.warning("단계 기록 실패: %s", type(e).__name__)
            t = perf_counter()
            try:
                yield
            finally:
                steps[name] = round(perf_counter() - t, 3)

        def timed_out() -> None:
            record.update(seconds=perf_counter() - started, error_stage=stage, error_type="Timeout",
                          error=f"제한 시간 {self.config.worker.max_document_seconds}초를 넘김")
            try:
                log.error("%s: %s (%s 단계). 작업자를 끝냅니다", job.obj.name, record["error"], stage)
                self.state.fail(job, dict(record), permanent=True)
            finally:
                os._exit(75)  # 네이티브 코드에 갇힌 파서는 프로세스를 끝내야만 멈춘다

        with _Lease(self.state, job, timed_out) as lease, tempfile.TemporaryDirectory(prefix="doc-indexer-") as tmp:
            try:
                if job.action == "delete":
                    with step("delete"):
                        self.store.delete_document(job.doc_id)
                else:
                    self._index(job, lease, step, record, Path(tmp))
                record["seconds"] = round(perf_counter() - started, 3)
                status = self.state.finish(job, record)
                self._service_failures = 0
                log.info("%s %s: %s (%.1f초, 청크 %s개)", job.obj.name, job.action, status, record["seconds"],
                         record.get("chunk_count", "-"))
                return status
            except LeaseLost:
                log.warning("%s: 다른 작업자가 이어받아 결과를 버립니다", job.obj.name)
                if stage in ("store", "cleanup"):
                    self._drop_own_vectors(job)
                record.update(seconds=round(perf_counter() - started, 3), error_stage=stage, error="임대가 끝나 결과를 버림")
                self.state.abandon(job, record)
                return "abandoned"
            except Exception as e:
                record.update(seconds=round(perf_counter() - started, 3), error_stage=stage, error_type=type(e).__name__,
                              error=self.config.redact(str(e) or type(e).__name__)[:2000])
                log.error("%s: %s 단계 실패: %s: %s", job.obj.name, stage, record["error_type"], record["error"])
                if stage in ("store", "cleanup"):
                    self._drop_own_vectors(job)
                try:
                    status = self.state.fail(job, record, isinstance(e, PermanentError))
                except LeaseLost:
                    self.state.abandon(job, record)
                    return "abandoned"
                if stage in ("embed", "store", "cleanup", "delete"):
                    self._service_failures += 1
                    if self._service_failures >= self.config.worker.stop_after_failures:
                        raise ServiceDown(f"{stage} 단계가 연속 {self._service_failures}번 실패했습니다: {record['error']}") from e
                return "failed" if status == "failed" else "retry"

    def _drop_own_vectors(self, job: Job) -> None:
        """실패한 실행이 쓴 벡터를 바로 지운다. 이것도 실패하면 다음 작업자의 sweep 이 지운다."""
        try:
            if not self.state.is_active(job):
                self.store.delete_runs(job.doc_id, [job.run_id])
                self.state.vectors_removed([job.run_id])
        except Exception as e:
            log.warning("남은 벡터 정리를 다음 실행으로 미룹니다: %s", type(e).__name__)

    def _index(self, job: Job, lease: _Lease, step, record: dict[str, Any], tmp: Path) -> None:
        path = tmp / f"source{PurePosixPath(job.obj.name).suffix.lower()}"
        with step("fetch"):
            self.source(job.source).fetch(job.obj, path)
        sha = hashlib.sha256()
        with path.open("rb") as f:
            while block := f.read(1 << 20):
                sha.update(block)
        digest = sha.hexdigest()
        record.update(content_sha256=digest, size=path.stat().st_size)

        if job.has_active and digest == job.content_sha256 and job.indexed_config == self.config.fingerprint:
            record["action"] = "unchanged"  # 날짜만 바뀌고 내용은 같다
        else:
            self._embed_and_store(job, lease, step, record, tmp, path, digest)
        with step("cleanup"):
            if stale := self.state.stale_runs(job):
                self.store.delete_runs(job.doc_id, stale)
                self.state.vectors_removed(stale)

    def _embed_and_store(self, job: Job, lease: _Lease, step, record, tmp: Path, path: Path, digest: str) -> None:
        steps = record["step_seconds"]
        with step("parse"):
            parsed = self.parser.parse(path, tmp)
        steps.update({k: round(v, 3) for k, v in parsed.seconds.items()})
        chunks = parsed.chunks
        record.update(
            parser=parsed.parser, parser_version=self.config.parser_version, converter=parsed.converter, parse_detail=parsed.detail, warnings=parsed.warnings,
            page_count=parsed.page_count, review_pages=parsed.review_pages, chunk_count=len(chunks), token_count=sum(c.token_count for c in chunks),
            embed_model=self.embedder.model, dimension=self.embedder.dimension)
        lease.check()

        vectors: list[list[float]] = []
        with step("embed"):
            title = PurePosixPath(job.obj.name).stem
            for i in range(0, len(chunks), 64):
                vectors += self.embedder.embed_documents([c.text for c in chunks[i:i + 64]], title)
                lease.check()
        if len(vectors) != len(chunks) or any(len(v) != self.embedder.dimension for v in vectors):
            raise RuntimeError("임베딩 결과의 개수나 차원이 요청과 다릅니다")

        rows = [
            VectorRow(f"{job.run_id}-{i:05d}", job.doc_id, job.run_id, job.source, job.obj.name, job.obj.uri, i, c.text,
                      c.content, list(c.headings), c.page_start, c.page_end, c.token_count,
                      bool(getattr(c, "needs_review", False)), self.embedder.model, v)
            for i, (c, v) in enumerate(zip(chunks, vectors))
        ]
        with step("store"):
            if rows:
                self.state.mark_writing(job)
                self.store.write(rows)
            # 새 벡터를 다 쓴 뒤에 유효한 것으로 바꾸고, 옛 벡터는 cleanup 에서 지운다.
            self.state.activate(job, digest, len(rows))


# -- search --------------------------------------------------------------------
def search(state: State, embedder: Embedder, store: VectorStore, query: str, limit: int = 5) -> list[Hit]:
    """색인을 확인하는 검색. 교체되는 중인 옛 벡터는 상태 DB 로 걸러 낸다."""
    hits = store.search(embedder.embed_query(query), limit * 3)
    active = state.active(list({h.run_id for h in hits}))
    return [h for h in hits if h.run_id in active][:limit]


def prepare(config: Config, create: bool) -> tuple[State, Embedder, VectorStore]:
    state, embedder, store = State(config), config.build_embedder(), config.build_store()
    if create:
        state.init()
    state.bind_index(embedder.model, embedder.dimension, store.target, create)
    store.ensure(embedder.model, embedder.dimension, create)
    return state, embedder, store


__all__ = ["ConfigError", "ScanResult", "ServiceDown", "Worker", "prepare", "scan", "search"]
