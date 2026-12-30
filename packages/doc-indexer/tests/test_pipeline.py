import multiprocessing
import os
import threading
import time
import unicodedata

import pytest

from doc_indexer.config import ConfigError, load_config
from doc_indexer.model import PermanentError, SourceObject
from doc_indexer.pipeline import ServiceDown, Worker, scan, search
from doc_indexer.state import State
from helpers import HashEmbedder


def test_index_then_nothing_to_do(env):
    env.write("규정.txt", "제1장 총칙\n제1조 연차휴가는 15일이다.\n")
    assert env.run() == {"indexed": 1}
    ids = set(env.store.rows)
    assert env.run() == {}
    assert set(env.store.rows) == ids
    r = env.runs("규정.txt")[0]
    assert r["status"] == "succeeded" and r["parser"] and r["seconds"] > 0 and r["finished_at"]
    assert {"fetch", "parse", "chunk", "embed", "store", "cleanup"} <= set(r["step_seconds"])
    assert (r["embed_model"], r["dimension"]) == ("hash-test", 128)


def test_changed_document_replaces_old_chunks(env):
    env.write("a.txt", "옛날 내용입니다")
    env.run()
    env.write("a.txt", "새로운 내용으로 바꿨습니다")
    assert env.run() == {"indexed": 1}
    assert "새로운" in env.store.texts() and "옛날" not in env.store.texts()


def test_touched_but_same_content_is_not_parsed_again(env):
    env.write("a.txt", "내용")
    env.run()
    before = set(env.store.rows)
    os.utime(env.docs / "a.txt", (1, 1))
    assert env.run() == {"indexed": 1}
    assert env.runs("a.txt")[0]["action"] == "unchanged" and set(env.store.rows) == before


def test_deleted_and_restored(env):
    env.write("a.txt", "가나다")
    env.write("b.txt", "라마바")
    env.run()
    (env.docs / "a.txt").unlink()
    assert env.run() == {"deleted": 1}
    assert "가나다" not in env.store.texts() and "라마바" in env.store.texts()
    assert env.doc("a.txt")["status"] == "deleted"
    env.write("a.txt", "가나다")
    assert env.run() == {"indexed": 1}
    assert "가나다" in env.store.texts()


def test_chunk_setting_change_reindexes(env):
    env.write("a.txt", "문장입니다. " * 200)
    env.run()
    n = len(env.store.rows)
    env.raw["parser"]["chunk_size"] = 200
    env.reload()
    assert env.run() == {"indexed": 1}
    assert len(env.store.rows) > n and len({r.run_id for r in env.store.rows.values()}) == 1


def test_model_change_is_refused(env):
    with pytest.raises(ConfigError):
        env.state.bind_index("other-model", 128, "memory", True)
    with pytest.raises(ConfigError):
        env.state.bind_index("hash-test", 256, "memory", True)
    with pytest.raises(ConfigError):
        env.state.bind_index("hash-test", 128, "elsewhere", True)


def test_failure_retries_then_gives_up_and_keeps_old_version(env):
    env.write("a.txt", "첫 번째 판\n" + "긴 문장이 이어집니다. " * 200)
    env.run()
    old = set(env.store.rows)
    env.write("a.txt", "두 번째 판\n" + "다른 문장이 이어집니다. " * 200)
    env.store.fail = 3
    env.scan()
    assert env.worker().run() == {"retry": 2, "failed": 1}
    assert set(env.store.rows) == old  # 절반만 쓴 것은 지우고 옛 판은 그대로 둔다
    d = env.doc("a.txt")
    assert d["status"] == "failed" and d["last_error"]
    assert "sig=abc" not in d["last_error"]
    assert env.run() == {}  # 원본이 그대로면 실패한 문서를 계속 건드리지 않는다
    assert env.state.requeue("failed", None) == 1
    assert env.worker().run() == {"indexed": 1}
    assert "두 번째" in env.store.texts() and "첫 번째" not in env.store.texts()


def test_permanent_error_is_not_retried(env, monkeypatch):
    env.write("a.txt", "내용")

    def boom(*a):
        raise PermanentError("암호가 걸린 문서")
    monkeypatch.setattr(env.parser, "parse", boom)
    assert env.run() == {"failed": 1}
    assert env.runs("a.txt")[0]["error_stage"] == "parse"


def test_service_outage_stops_worker(env):
    env.raw["worker"]["retry_seconds"] = 600
    env.reload()
    for i in range(8):
        env.write(f"{i}.txt", f"문서 {i}")
    env.store.fail = 99
    env.scan()
    with pytest.raises(ServiceDown):
        env.worker().run()
    assert env.state.summary()["status"] == {"pending": 8}


def test_empty_and_unsupported(env):
    env.write("빈.txt", "   \n")
    env.write("영상.mp4", "x")
    env.write("~$잠금.docx", "x")
    env.run()
    assert env.state.summary()["status"] == {"empty": 1, "unsupported": 1}


def test_failed_listing_never_deletes(env):
    env.write("a.txt", "가")
    env.run()

    class Broken:
        def list(self):
            yield SourceObject("other", "other.txt", "1")
            raise ConnectionError("끊김")
    r = scan(env.config, env.state, sources={"local": Broken()})
    assert r.errors and r.deleted == 0
    assert env.doc("a.txt")["status"] == "indexed"


def test_mass_delete_needs_confirmation(env):
    for i in range(12):
        env.write(f"{i}.txt", f"문서 {i}")
    env.run()
    for p in env.docs.iterdir():
        p.unlink()
    r = env.scan()
    assert r.errors and r.deleted == 0
    assert env.scan(allow_mass_delete=True).deleted == 12
    assert env.worker().run() == {"deleted": 12}
    assert not env.store.rows


def test_changed_while_processing_is_queued_again(env):
    env.write("a.txt", "처음")

    def change():
        env.store.on_write = None
        env.write("a.txt", "처리하는 사이에 바뀜")
        env.scan()
    env.store.on_write = change
    env.scan()
    assert env.worker().run() == {"pending": 1, "indexed": 1}
    assert "바뀜" in env.store.texts() and "처음" not in env.store.texts()


def test_deleted_while_processing(env):
    env.write("a.txt", "처음")

    def remove():
        env.store.on_write = None
        (env.docs / "a.txt").unlink()
        env.scan()
    env.store.on_write = remove
    env.scan()
    assert env.worker().run() == {"deleting": 1, "deleted": 1}
    assert not env.store.rows


def test_lost_lease_discards_result(env):
    """멈췄던 작업자가 뒤늦게 깨어나도 새 결과를 망치지 않는다."""
    env.write("a.txt", "내용")
    env.scan()
    late = env.worker()
    job = env.state.claim("late")

    def takeover():
        env.store.on_write = None
        env.sql("UPDATE doc_indexer.documents SET lease_until=now()-interval '1 s' WHERE doc_id=%s", job.doc_id)
        mine = dict(env.store.rows)
        assert env.worker().run() == {"indexed": 1}
        env.store.rows.update(mine)  # 새 작업자가 정리한 뒤에도 늦은 쓰기가 이어진 경우
    env.store.on_write = takeover
    assert late.process(job) == "abandoned"
    d = env.doc("a.txt")
    assert d["status"] == "indexed"
    assert {r.run_id for r in env.store.rows.values()} == {str(d["active_run"])}


def test_crash_after_partial_write_is_cleaned(env):
    env.write("a.txt", "내용")
    env.scan()
    job = env.state.claim("dead")
    env.state.mark_writing(job)
    from doc_indexer.model import VectorRow
    env.store.write([VectorRow("x", job.doc_id, job.run_id, "local", "a.txt", "", 0, "찌꺼기", "", [], None, None, 1, False, "m", [1.0] * 128)])
    env.sql("UPDATE doc_indexer.documents SET lease_until=now()-interval '1 s' WHERE doc_id=%s", job.doc_id)
    assert env.worker().run() == {"indexed": 1}
    assert "찌꺼기" not in env.store.texts()
    assert [r["status"] for r in env.runs("a.txt")] == ["succeeded", "abandoned"]


def test_document_that_kills_workers_ends_as_failed(env):
    env.write("a.txt", "내용")
    env.scan()
    for _ in range(3):
        assert env.state.claim("dead")
        env.sql("UPDATE doc_indexer.documents SET lease_until=now()-interval '1 s' WHERE index_name=%s", env.config.index)
    assert env.state.claim("dead") is None
    assert env.doc("a.txt")["status"] == "failed"


def test_heartbeat_keeps_slow_document(env, monkeypatch):
    env.raw["worker"].update(lease_seconds=1)
    env.reload()
    env.write("a.txt", "내용")
    env.scan()
    real = env.parser.parse
    monkeypatch.setattr(env.parser, "parse", lambda *a: (time.sleep(2.5), real(*a))[1])
    t = threading.Thread(target=env.worker().run)
    t.start()
    time.sleep(2)
    assert env.state.claim("thief") is None
    t.join()
    assert env.doc("a.txt")["status"] == "indexed"


def _hang(path):
    cfg = load_config(path)

    class Slow:
        def parse(self, *a):
            time.sleep(60)
    Worker(cfg, State(cfg), Slow(), HashEmbedder(), None).run()


def test_hung_document_ends_the_process(env):
    env.raw["worker"].update(max_document_seconds=1)
    env.reload()
    env.write("a.txt", "내용")
    env.scan()
    p = multiprocessing.get_context("fork").Process(target=_hang, args=(env.path,))
    p.start()
    p.join(20)
    assert p.exitcode == 75
    assert env.doc("a.txt")["status"] == "failed" and env.runs("a.txt")[0]["error_type"] == "Timeout"


def test_concurrent_workers_process_each_document_once(env):
    for i in range(40):
        env.write(f"{i}.txt", f"문서 번호 {i}")
    env.scan()
    results = []
    ts = [threading.Thread(target=lambda: results.append(env.worker().run())) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(r.get("indexed", 0) for r in results) == 40
    assert env.sql("SELECT count(*) FROM doc_indexer.runs WHERE index_name=%s", env.config.index)[0][0] == 40
    assert len(env.store.rows) == 40


def test_search_hides_chunks_being_replaced(env):
    env.write("a.txt", "연차휴가 규정")
    env.run()
    r = next(iter(env.store.rows.values()))
    from dataclasses import replace
    env.store.write([replace(r, chunk_id="old", run_id="00000000-0000-0000-0000-000000000000")])
    hits = search(env.state, HashEmbedder(), env.store, "연차휴가")
    assert [h.chunk_id for h in hits] == [r.chunk_id]


def test_config_rejects_literal_secrets(env):
    for bad in ({"password": "x"}, {"api_key": "x"}, {"endpoint_url": "https://u:p@h"}, {"connection_string": "x"}):
        env.raw["store"] = {"type": "weaviate", **bad}
        with pytest.raises(ConfigError):
            env.reload()


def test_chunker_upgrade_reindexes_unchanged_documents(env, monkeypatch):
    env.write("a.txt", "내용")
    env.run()
    assert env.run() == {}
    before = set(env.store.rows)
    monkeypatch.setattr("doc_indexer.config.metadata.version", lambda name: "99.0.0")
    env.reload()
    assert env.worker().run() == {}  # 새 버전 작업자는 scan 이 다시 등록하기 전의 문서를 건드리지 않는다
    assert env.run() == {"indexed": 1}
    r = env.runs("a.txt")
    assert (r[0]["action"], r[0]["parser_version"]) == ("index", "99.0.0") and r[1]["parser_version"] != "99.0.0"
    assert not before & set(env.store.rows)


def test_old_chunker_is_refused(env, monkeypatch):
    monkeypatch.setattr("doc_indexer.config.metadata.version", lambda name: "0.2.0")
    with pytest.raises(ConfigError):
        env.reload()


def test_warnings_are_recorded(env, monkeypatch):
    env.write("a.txt", "내용")
    real = env.parser.lc.parse

    def parse(*a):
        doc = real(*a)
        doc.warnings.append("변경 추적으로 삭제된 내용 3곳을 뺐습니다")
        return doc
    monkeypatch.setattr(env.parser.lc, "parse", parse)
    env.run()
    assert env.runs("a.txt")[0]["warnings"] == ["변경 추적으로 삭제된 내용 3곳을 뺐습니다"]


def test_mac_file_names_match_typed_korean(env):
    """Mac 은 파일 이름의 한글을 자모로 풀어 저장한다."""
    mac = unicodedata.normalize("NFD", "명절_현황.txt")
    env.write(mac, "지원 자금")
    env.write("기타.txt", "다른 문서")
    env.raw["sources"][0]["include"] = ["*명절*"]
    env.reload()
    assert env.run() == {"indexed": 1}
    assert [r["name"] for r in env.runs("%명절%")] == ["명절_현황.txt"]
    assert [r.name for r in env.store.rows.values()] == ["명절_현황.txt"]
    assert env.state.requeue(None, "%명절%") == 1
