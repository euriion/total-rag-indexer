"""저장소 연결 시험. 로컬 서버와 에뮬레이터를 쓰며, 환경 변수가 없으면 건너뛴다 (tests/README.md)."""
import os
import socket
import uuid
from datetime import timezone

import pytest

from doc_indexer.config import ConfigError, build
from doc_indexer.model import PermanentError, VectorRow
from helpers import HashEmbedder

FILES = {"docs/규정 모음.txt": "첫 문서", "docs/하위/보고서.txt": "둘째 문서", "other/제외.txt": "x"}


def need(name):
    if not (v := os.environ.get(name)):
        pytest.skip(f"{name} 이 없습니다")
    return v


def check_source(src, tmp_path, change):
    """목록, 내려받기, 바뀐 버전 감지, 바뀐 뒤에 옛 버전 요청이 실패하는지 확인한다."""
    objs = {o.name: o for o in src.list()}
    assert set(objs) == {"규정 모음.txt", "보고서.txt"}
    out = tmp_path / "f"
    for o in objs.values():
        src.fetch(o, out)
        assert out.read_text("utf-8") in FILES.values()
        assert o.modified_at.astimezone(timezone.utc) and o.uri and o.version
    assert {o.key: o.version for o in src.list()} == {o.key: o.version for o in objs.values()}
    old = objs["규정 모음.txt"]
    change()
    new = {o.name: o for o in src.list()}["규정 모음.txt"]
    assert new.key == old.key and new.version != old.version
    with pytest.raises(Exception):
        src.fetch(old, out)
    src.fetch(new, out)
    assert out.read_text("utf-8") == "바뀐 문서 내용"


def test_gcs(tmp_path):
    need("STORAGE_EMULATOR_HOST")
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import storage

    c = storage.Client(project="p", credentials=AnonymousCredentials())
    b = c.create_bucket(f"b-{uuid.uuid4().hex[:8]}")
    for k, v in FILES.items():
        b.blob(k).upload_from_string(v)
    src = build("source", "gcs", {"bucket": b.name, "prefix": "docs/", "project": "p"})
    check_source(src, tmp_path, lambda: b.blob("docs/규정 모음.txt").upload_from_string("바뀐 문서 내용"))


def test_s3(tmp_path, monkeypatch):
    from moto.server import ThreadedMotoServer

    monkeypatch.setenv("K", "id")
    monkeypatch.setenv("S", "secret")
    server = ThreadedMotoServer(port=0)
    server.start()
    try:
        url = "http://%s:%s" % server.get_host_and_port()
        opts = {"bucket": "bkt", "prefix": "docs/", "region": "us-east-1", "endpoint_url": url,
                "access_key_id_env": "K", "secret_access_key_env": "S"}
        src = build("source", "s3", opts)
        src.client.create_bucket(Bucket="bkt")
        for k, v in FILES.items():
            src.client.put_object(Bucket="bkt", Key=k, Body=v.encode())
        for i in range(1005):  # 목록이 한 쪽(1000개)을 넘는 경우
            src.client.put_object(Bucket="bkt", Key=f"many/{i}", Body=b"")
        assert sum(1 for _ in build("source", "s3", {**opts, "prefix": "many/"}).list()) == 1005
        check_source(src, tmp_path, lambda: src.client.put_object(
            Bucket="bkt", Key="docs/규정 모음.txt", Body="바뀐 문서 내용".encode()))
    finally:
        server.stop()


def test_azure(tmp_path):
    need("AZURITE_CONNECTION_STRING")
    name = f"c-{uuid.uuid4().hex[:8]}"
    src = build("source", "azure", {"container": name, "prefix": "docs/", "connection_string_env": "AZURITE_CONNECTION_STRING"})
    src.container.create_container()
    for k, v in FILES.items():
        src.container.upload_blob(k, v.encode())
    check_source(src, tmp_path, lambda: src.container.upload_blob("docs/규정 모음.txt", "바뀐 문서 내용".encode(), overwrite=True))
    assert all("sig=" not in o.uri and "%" not in o.uri.split("/docs/")[1] for o in src.list())


def test_sftp(tmp_path):
    import paramiko

    host, port = need("TEST_SFTP").split(":")
    t = paramiko.Transport(socket.create_connection((host, int(port))))
    t.start_client()
    key = t.get_remote_server_key()
    t.auth_password("user", "pass")
    sftp = paramiko.SFTPClient.from_transport(t)
    root = f"docs/{uuid.uuid4().hex[:8]}"
    for d in (root, f"{root}/docs", f"{root}/docs/하위", f"{root}/other"):
        sftp.mkdir(d)

    def put(k, v):
        with sftp.open(f"{root}/{k}", "w") as f:
            f.write(v)
    for k, v in FILES.items():
        put(k, v)
    known = tmp_path / "known_hosts"
    known.write_text(f"[{host}]:{port} {key.get_name()} {key.get_base64()}\n")
    os.environ["SFTP_PW"] = "pass"
    opts = {"host": host, "port": int(port), "username": "user", "path": f"{root}/docs", "password_env": "SFTP_PW"}
    check_source(build("source", "sftp", {**opts, "known_hosts": str(known)}), tmp_path,
                 lambda: put("docs/규정 모음.txt", "바뀐 문서 내용"))
    empty = tmp_path / "empty"
    empty.write_text("")
    with pytest.raises(paramiko.SSHException):  # 모르는 서버에는 비밀번호를 보내지 않는다
        next(build("source", "sftp", {**opts, "known_hosts": str(empty)}).list())


def test_gdrive_with_fake_responses(tmp_path):
    """공식 클라이언트에 가짜 HTTP 응답을 준다. 실제 Google Drive 에는 접속하지 않는다."""
    import json
    from urllib.parse import parse_qs, urlparse

    import httplib2
    from googleapiclient.discovery import build as gbuild

    T = "2026-12-01T00:00:00.000Z"
    doc = "application/vnd.google-apps.document"
    pages = {
        ("root", None): {"nextPageToken": "2", "files": [
            {"id": "f1", "name": "보고서.pdf", "mimeType": "application/pdf", "modifiedTime": T, "md5Checksum": "m1", "size": "3"},
            {"id": "sub", "name": "하위", "mimeType": "application/vnd.google-apps.folder", "modifiedTime": T}]},
        ("root", "2"): {"files": [
            {"id": "g1", "name": "회의록", "mimeType": doc, "modifiedTime": T},
            {"id": "s1", "name": "바로가기", "mimeType": "application/vnd.google-apps.shortcut", "modifiedTime": T}]},
        ("sub", None): {"files": [
            {"id": "f2", "name": "잠금.pdf", "mimeType": "application/pdf", "modifiedTime": T, "md5Checksum": "m2", "size": "3",
             "capabilities": {"canDownload": False}}]},
    }

    class Http:
        def request(self, uri, method="GET", body=None, headers=None, **kw):
            u = urlparse(uri)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            status, ctype = 200, "application/json"
            if u.path.endswith("/files"):
                assert q["supportsAllDrives"] == q["includeItemsFromAllDrives"] == "true"
                data = json.dumps(pages[(q["q"].split("'")[1], q.get("pageToken"))]).encode()
            elif u.path.endswith("/export"):
                assert "wordprocessingml" in q["mimeType"]
                data, ctype = b"DOCX", "application/octet-stream"
            elif q.get("alt") == "media":
                data, ctype = b"PDF", "application/octet-stream"
            else:
                data = b'{"id": "root"}'
            return httplib2.Response({"status": status, "content-type": ctype, "content-length": str(len(data))}), data

        def close(self):
            pass

    src = build("source", "gdrive", {"folder_id": "root", "service": gbuild("drive", "v3", http=Http(), static_discovery=True)})
    objs = {o.name: o for o in src.list()}
    assert set(objs) == {"보고서.pdf", "회의록.docx", "잠금.pdf"}
    out = tmp_path / "f"
    src.fetch(objs["보고서.pdf"], out)
    assert out.read_bytes() == b"PDF"
    src.fetch(objs["회의록.docx"], out)
    assert out.read_bytes() == b"DOCX"
    with pytest.raises(PermanentError):
        src.fetch(objs["잠금.pdf"], out)
    pages[("sub", None)]["incompleteSearch"] = True
    with pytest.raises(RuntimeError):
        list(src.list())


# -- 임베딩 ---------------------------------------------------------------------
@pytest.mark.parametrize("model", ["gemini-embedding-2", "gemini-embedding-001"])
def test_gemini_request_shape(model):
    """공식 SDK 가 보내는 요청을 가짜 서버로 받아 본다. 실제 Gemini 에는 접속하지 않는다."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from google.oauth2.credentials import Credentials

    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen.append((self.path, body))
            if len(seen) == 1:
                self.send_response(429)
                self.end_headers()
                return
            reqs = body.get("requests")
            vec = {"values": [3.0, 4.0]}
            data = json.dumps({"embeddings": [vec] * len(reqs)} if reqs else {"embedding": vec}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    e = build("embedder", "gemini", {"project": "p", "location": "us", "model": model, "dimension": 2, "batch_size": 2,
                                     "base_url": f"http://127.0.0.1:{srv.server_port}", "credentials": Credentials("fake")})
    assert e.embed_documents(["가", "나", "다"], "제목") == [[0.6, 0.8]] * 3
    e.embed_query("질문")
    srv.shutdown()
    text = json.dumps(seen, ensure_ascii=False)
    print(text)
    assert all("/locations/us/" in path for path, _ in seen)
    if model == "gemini-embedding-2":
        assert "title: 제목 | text: 가" in text and "task: search result | query: 질문" in text and "taskType" not in text
    else:
        assert "RETRIEVAL_DOCUMENT" in text and "RETRIEVAL_QUERY" in text and "title: 제목" not in text


def test_gemini_location_is_required():
    with pytest.raises(ConfigError):
        build("embedder", "gemini", {"project": "p"})


# -- 벡터 저장소 -----------------------------------------------------------------
def rows(doc, run, texts):
    e = HashEmbedder()
    return [VectorRow(f"{run}-{i}", doc, run, "s", "이름 'x' \"y\".pdf", "gs://b/x", i, t, t, ["제1장", "제1조"], 1 if i else None, 2, 5, bool(i % 2),
                      e.model, e._v(t)) for i, t in enumerate(texts)]


def check_store(make):
    store = make()
    with pytest.raises(ConfigError):
        store.ensure("hash-test", 128, False)
    store.ensure("hash-test", 128, True)
    store = make()
    store.ensure("hash-test", 128, False)
    with pytest.raises(ConfigError):
        store.ensure("other", 128, False)
    q = HashEmbedder().embed_query("연차휴가는 며칠? 15일 인용")
    r1, r2, r3 = (str(uuid.uuid4()) for _ in range(3))
    store.write(rows("d1", r1, ["연차휴가는 며칠? 15일\n\"인용\" 'ㄱ' \\ 역슬래시", "출장비 정산 절차"] + [f"기타 {i}" for i in range(248)]))
    store.write(rows("d2", r2, ["보안 점검 결과"]))
    hits = store.search(q, 3)
    assert hits[0].text.startswith("연차휴가는 며칠? 15일\n\"인용\" 'ㄱ' \\") and hits[0].run_id == r1 and hits[0].page_start is None
    assert 0 < hits[0].distance < 1 and hits == sorted(hits, key=lambda h: h.distance)
    store.write(rows("d1", r3, ["연차휴가는 20일"]))
    store.delete_runs("d1", [r1])
    left = store.search(q, 500)
    assert {(h.doc_id, h.run_id) for h in left} == {("d1", r3), ("d2", r2)} and len(left) == 2
    store.delete_document("d1")
    assert [h.doc_id for h in store.search(q, 10)] == ["d2"]
    store.delete_document("없음")


def test_weaviate():
    host, http, grpc = need("TEST_WEAVIATE").split(":")
    name = f"t{uuid.uuid4().hex[:8]}"
    made = []

    def make():
        made.append(build("store", "weaviate", {"collection": name, "host": host, "http_port": int(http),
                                                "grpc_port": int(grpc), "secure": False}))
        return made[-1]
    try:
        check_store(make)
    finally:
        [s.client.close() for s in made]


def test_firestore():
    need("FIRESTORE_EMULATOR_HOST")
    name = f"t{uuid.uuid4().hex[:8]}"
    check_store(lambda: build("store", "firestore", {"project": "demo-test", "collection": name, "location": "asia-northeast3"}))
    with pytest.raises(ConfigError):
        build("store", "firestore", {"project": "demo-test", "collection": "x", "location": "asia-northeast3"}).ensure("m", 3072, True)


class DuckBigQuery:
    """BigQuery 문장을 DuckDB 로 옮겨 실행하는 대역. VECTOR_SEARCH 는 전체를 비교하는 계산으로 바꾼다.

    문장의 뜻이 맞는지만 본다. 실제 BigQuery 의 권한, 할당량, 문법 차이는 확인하지 못한다.
    """

    def __init__(self):
        import duckdb
        self.db, self.tables, self.sets = duckdb.connect(), {}, {}
        self.db.execute("ATTACH ':memory:' AS p")

    def _get(self, d, k):
        from google.api_core.exceptions import NotFound
        if k not in d:
            raise NotFound(k)
        return d[k]

    def get_dataset(self, k):
        return self._get(self.sets, k)

    def create_dataset(self, ds):
        self.sets[f"{ds.project}.{ds.dataset_id}"] = ds
        self.db.execute(f"CREATE SCHEMA {ds.project}.{ds.dataset_id}")
        return ds

    def get_table(self, k):
        return self._get(self.tables, k)

    def create_table(self, t):
        kinds = {"STRING": "TEXT", "INTEGER": "BIGINT", "INT64": "BIGINT", "FLOAT64": "DOUBLE", "FLOAT": "DOUBLE",
                 "BOOL": "BOOLEAN", "BOOLEAN": "BOOLEAN", "TIMESTAMP": "TIMESTAMPTZ"}
        cols = ", ".join(f"{f.name} {kinds[f.field_type]}{'[]' if f.mode == 'REPEATED' else ''}" for f in t.schema)
        self.db.execute(f"CREATE TABLE {t.project}.{t.dataset_id}.{t.table_id} ({cols})")
        self.tables[f"{t.project}.{t.dataset_id}.{t.table_id}"] = t

    def query(self, sql, job_config, location):
        import re

        import sqlglot
        assert location == "asia-northeast3"
        params = {p.name: getattr(p, "values", None) or p.value for p in job_config.query_parameters}
        if "VECTOR_SEARCH" in sql:
            sqlglot.parse_one(sql, read="bigquery")
            table, k = re.search(r"TABLE `(.+?)`", sql)[1], re.search(r"top_k => (\d+)", sql)[1]
            sql = (f"SELECT chunk_id, doc_id, run_id, name, uri, text, page_start, list_cosine_distance(embedding, $q) AS distance "
                   f"FROM {table} ORDER BY distance LIMIT {k}")
        else:
            sql = sqlglot.transpile(sql, read="bigquery", write="duckdb")[0]
        cur = self.db.execute(sql, params)
        names = [d[0] for d in cur.description]
        out = [dict(zip(names, r)) for r in cur.fetchall()]
        return type("Job", (), {"result": lambda self, timeout: out})()


def test_bigquery_with_duckdb_stand_in(monkeypatch):
    from doc_indexer.stores import bigquery as mod
    client = DuckBigQuery()
    opts = {"project": "p", "dataset": "d", "table": "t", "location": "asia-northeast3", "client": client}
    monkeypatch.setattr(mod, "_MAX_BYTES", 200_000)  # 나누어 보내는 경로도 지난다
    check_store(lambda: build("store", "bigquery", opts))
    got = client.db.execute("SELECT headings, needs_review, page_start, len(embedding) FROM p.d.t").fetchall()
    assert got == [(["제1장", "제1조"], False, None, 128)]
    with pytest.raises(ConfigError):
        build("store", "bigquery", {**opts, "location": "US"}).ensure("hash-test", 128, False)
