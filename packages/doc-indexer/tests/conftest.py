"""실제 PostgreSQL 이 필요하다: TEST_DATABASE_URL=postgresql://... (tests/README.md 참고)"""
import os
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent))

from doc_indexer.config import load_config  # noqa: E402
from doc_indexer.model import Hit  # noqa: E402
from doc_indexer.parsing import DocumentParser  # noqa: E402
from doc_indexer.pipeline import Worker, scan  # noqa: E402
from doc_indexer.state import State  # noqa: E402
from helpers import HashEmbedder  # noqa: E402

DSN = os.environ.get("TEST_DATABASE_URL")


class MemoryStore:
    target = destination = "memory"

    def __init__(self):
        self.rows = {}
        self.fail = 0
        self.on_write = None

    def ensure(self, *a):
        pass

    def write(self, rows):
        for i, r in enumerate(rows):
            if self.fail and i == len(rows) // 2:  # 절반만 쓰고 실패한다
                self.fail -= 1
                raise RuntimeError("저장 실패 password=hunter2 https://x.test/a?sig=abc")
            self.rows[r.chunk_id] = r
        if self.on_write:
            self.on_write()

    def delete_runs(self, doc_id, run_ids):
        self.rows = {k: r for k, r in self.rows.items() if not (r.doc_id == doc_id and r.run_id in run_ids)}

    def delete_document(self, doc_id):
        self.rows = {k: r for k, r in self.rows.items() if r.doc_id != doc_id}

    def search(self, vector, limit):
        hits = [Hit(r.chunk_id, r.doc_id, r.run_id, r.name, r.uri, r.text, r.page_start,
                    1 - sum(a * b for a, b in zip(vector, r.embedding))) for r in self.rows.values()]
        return sorted(hits, key=lambda h: h.distance)[:limit]

    def texts(self):
        return "\n".join(r.text for r in self.rows.values())


class Env:
    def __init__(self, tmp: Path, monkeypatch):
        self.docs = tmp / "docs"
        self.docs.mkdir()
        self.path = tmp / "config.yaml"
        self.raw = {
            "index": f"t-{uuid.uuid4().hex[:8]}", "state": {"dsn_env": "TEST_DATABASE_URL"},
            "sources": [{"name": "local", "type": "local", "path": str(self.docs)}],
            "parser": {"merge_below": 0}, "worker": {"retry_seconds": 0},
            "embedder": {"type": "helpers:HashEmbedder"}, "store": {"type": "unused:Unused"},
        }
        self.store = MemoryStore()
        self.reload()
        self.state.init()
        self.state.bind_index("hash-test", 128, "memory", True)

    def reload(self):
        self.path.write_text(yaml.safe_dump(self.raw, allow_unicode=True), "utf-8")
        self.config = load_config(self.path)
        self.state = State(self.config)
        self.parser = DocumentParser(self.config.parser)

    def write(self, name, text):
        (self.docs / name).write_text(text, "utf-8")

    def scan(self, **kw):
        return scan(self.config, self.state, **kw)

    def worker(self, store=None):
        return Worker(self.config, self.state, self.parser, HashEmbedder(), store or self.store)

    def run(self):
        r = self.scan()
        assert not r.errors, r.errors
        return self.worker().run()

    def sql(self, q, *a):
        with psycopg.connect(DSN) as c:
            cur = c.execute(q, a)
            return cur.fetchall() if cur.description else None

    def doc(self, name):
        cols = "status, attempts, active_run, chunk_count, last_error, doc_id"
        row = self.sql(f"SELECT {cols} FROM doc_indexer.documents WHERE index_name=%s AND name=%s", self.config.index, name)[0]
        return dict(zip(cols.split(", "), row))

    def runs(self, name):
        return [r for r in self.state.history(name, 100)]


@pytest.fixture
def env(tmp_path, monkeypatch):
    if not DSN:
        pytest.skip("TEST_DATABASE_URL 이 없습니다")
    return Env(tmp_path, monkeypatch)
