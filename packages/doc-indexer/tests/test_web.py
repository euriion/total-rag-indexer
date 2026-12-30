import re

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from doc_indexer.web import cron  # noqa: E402
from doc_indexer.web.app import create_app  # noqa: E402
from doc_indexer.web.auth import COOKIE, IapAuth, Users  # noqa: E402
from test_jobs import SFTP, jenv  # noqa: E402, F401

PW = "맞는 비밀번호 1234"


def client(app, name=None):
    c = TestClient(app, base_url="https://test", headers={"origin": "https://test"}, follow_redirects=False)
    if name:
        assert c.post("/login", data={"name": name, "password": PW}).status_code == 303
    return c


@pytest.fixture
def web(jenv):  # noqa: F811
    users = Users(jenv.config.dsn)
    jenv.names = {r: f"{r}-{jenv.config.index}" for r in ("admin", "viewer")}
    for role, name in jenv.names.items():
        users.add(name, PW, role)
    jenv.app = create_app(jenv.config)
    jenv.admin, jenv.viewer = client(jenv.app, jenv.names["admin"]), client(jenv.app, jenv.names["viewer"])
    return jenv


def routes(app):
    found = list(app.routes)
    for r in app.routes:  # FastAPI 버전에 따라 묶음이 펼쳐져 있지 않다
        found += getattr(getattr(r, "original_router", None), "routes", [])
    for r in found:
        for m in getattr(r, "methods", None) or ():
            if m != "HEAD":
                yield m, re.sub(r"\{\w+\}", "1", r.path)


def test_everything_needs_login(web):
    anon, seen = client(web.app), 0
    for method, path in routes(web.app):
        if path in ("/login", "/logout", "/healthz"):
            continue
        r = anon.request(method, path)
        assert r.status_code == (303 if method == "GET" else 401), path
        seen += 1
    assert seen > 25


def test_viewer_cannot_change_anything(web):
    for method, path in routes(web.app):
        if method == "POST" and path not in ("/login", "/logout"):
            assert web.viewer.post(path).status_code == 403, path
    assert web.viewer.get("/sources/new").status_code == 403
    for path in ("/", "/documents", "/sources", "/schedules", "/jobs", "/audit"):
        r = web.viewer.get(path)
        assert r.status_code == 200 and 'method="post"' not in r.text.replace('<form method="post" action="/logout">', "").replace(
            '<form method="post" action="/documents/reprocess">', "")


def test_cross_site_requests_are_refused(web):
    for origin in ("https://evil.example", "null", ""):
        assert web.admin.post("/jobs/start", headers={"origin": origin}).status_code == 403
    assert not web.sql("SELECT 1 FROM doc_indexer.jobs WHERE index_name=%s", web.config.index)


def test_login(web):
    c, name = client(web.app), web.names["admin"]
    r = c.post("/login", data={"name": name, "password": PW, "next": "/jobs"})
    assert r.headers["location"] == "/jobs"
    assert all(s in r.headers["set-cookie"] for s in ("HttpOnly", "Secure", "SameSite=lax"))
    for bad in ("//evil.example", "https://evil.example", "/\\evil.example", "/\t/evil.example"):
        assert c.post("/login", data={"name": name, "password": PW, "next": bad}).headers["location"] == "/"
    token = c.cookies[COOKIE]
    c.post("/logout")
    assert client(web.app).get("/", cookies={COOKIE: token}).status_code == 303
    for _ in range(5):
        assert c.post("/login", data={"name": name, "password": "틀림"}).status_code == 401
    assert c.post("/login", data={"name": name, "password": PW}).status_code == 401  # 잠김


def test_source_life(web):
    web.write("규정.txt", "연차휴가는 15일이다")
    form = {"type": "local", "name": "사내 규정", "path": str(web.docs)}
    assert web.admin.post("/sources/test", data=form).json()["ok"]
    assert web.admin.post("/sources/save", data=form).status_code == 303
    assert "사내 규정" in web.admin.get("/sources").text
    r = web.admin.post("/sources/run", data={"name": "사내 규정"})
    web.tick()
    page = web.admin.get(r.headers["location"].split("?")[0]).text
    assert "성공" in page and "규정.txt" in page
    doc = re.search(r"/documents/(\w{32})", page)[0]
    page = web.admin.get(doc).text
    assert "색인됨" in page and "임베딩" in page and "사내 규정" in page
    assert "규정.txt" in web.admin.get("/documents", params={"q": "규정", "status": "indexed"}).text
    assert "규정.txt" not in web.admin.get("/documents", params={"q": "%"}).text
    assert web.admin.post("/sources/delete", data={"name": "사내 규정", "confirm": "다름"}).status_code == 400
    assert web.admin.post("/sources/delete", data={"name": "사내 규정", "confirm": "사내 규정"}).status_code == 303
    web.tick()
    assert web.stored() == ""
    log = web.admin.get("/audit").text
    assert all(s in log for s in ("저장소 추가", "지금 실행", "저장소 삭제", web.names["admin"]))


def test_secret_never_comes_back(web):
    assert web.admin.post("/sources/save", data=SFTP).status_code == 303
    pages = [web.admin.get(p).text for p in ("/sources", "/sources/edit?name=파일서버", "/audit")]
    assert "저장된 값 그대로" in pages[1] and not any("아주비밀" in p for p in pages)
    bad = web.admin.post("/sources/save", data={**SFTP, "name": "", "password_env": "또다른비밀"})
    assert bad.status_code == 400 and "또다른비밀" not in bad.text
    moved = {**SFTP, "original": "파일서버", "host": "evil.example", "password_env.mode": "keep"}
    assert "접속할 서버가 바뀌었습니다" in web.admin.post("/sources/test", data=moved).json()["detail"]


def test_schedule_life(web):
    form = {"name": "평일 새벽", "mode": "weekly", "days": ["1", "2", "3", "4", "5"], "time": "02:30", "timezone": "Asia/Seoul", "scope": "all"}
    assert web.admin.post("/schedules/save", data=form).status_code == 303
    page = web.admin.get("/schedules").text
    assert "매주 월·화·수·목·금 02:30" in page
    id = re.search(r"/schedules/(\d+)/edit", page)[1]
    assert 'value="02:30"' in web.admin.get(f"/schedules/{id}/edit").text
    for bad in ({"days": []}, {"time": ""}, {"scope": "some"}, {"timezone": "x"}, {"mode": "cron", "cron": "이상함"}):
        assert web.admin.post("/schedules/save", data={**form, **bad}).status_code == 400
    web.admin.post(f"/schedules/{id}/toggle", data={"enabled": "0"})
    assert "멈춤" in web.admin.get("/schedules").text
    assert web.admin.post(f"/schedules/{id}/run").status_code == 303
    assert web.admin.post(f"/schedules/{id}/delete").status_code == 303
    assert web.admin.get(f"/schedules/{id}/edit").status_code == 404


def test_names_are_escaped(web):
    web.write("<img src=x onerror=alert(1)>.txt", "내용")
    web.jobs.start("전체", None, "시험")
    web.tick()
    for path in ("/documents", "/jobs"):
        assert "<img" not in web.admin.get(path).text
    assert "script-src 'self'" in web.admin.get("/").headers["content-security-policy"]


def test_cron_round_trip():
    for c, text in {"*/15 * * * *": "15분마다", "5 * * * *": "매시 5분", "0 2 * * *": "매일 02:00", "0 9 * * 1,0": "매주 월·일 09:00",
                    "0 0 L * *": "매월 마지막 날 00:00", "0 2 * * 1-5": "cron 0 2 * * 1-5", "99 99 * * *": None}.items():
        if text:
            assert cron.describe(c) == text
        p = cron.parse(c)
        if p["mode"] != "cron" and c != "99 99 * * *":
            assert cron.build(p, p["days"]) == c


def test_iap(jenv, monkeypatch):  # noqa: F811
    """직접 만든 키로 서명해 확인한다. 실제 IAP 에는 접속하지 않는다."""
    import time

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from google.auth import jwt
    from google.auth.crypt import es256
    from google.oauth2 import id_token

    def pair():
        k = ec.generate_private_key(ec.SECP256R1())
        return es256.ES256Signer.from_string(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()), "k1"), \
            k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    signer, public = pair()
    monkeypatch.setattr(id_token, "_fetch_certs", lambda request, url: {"k1": public})
    aud = "/projects/1/locations/asia-northeast3/services/doc-indexer"
    jenv.raw["web"]["auth"], jenv.raw["web"]["auth_options"] = "iap", {"audience": aud, "admins": ["Boss@example.com"], "viewers": ["v@example.com"]}
    jenv.reload()
    c = client(create_app(jenv.config))

    def get(path="/", signer=signer, **claims):
        now = int(time.time())
        t = jwt.encode(signer, {"iss": "https://cloud.google.com/iap", "aud": aud, "iat": now, "exp": now + 300, "email": "boss@example.com", **claims})
        return c.get(path, headers={"x-goog-iap-jwt-assertion": t.decode()}).status_code
    assert get() == 200 and get("/sources/new") == 200
    assert get("/sources/new", email="v@example.com") == 403
    assert get(email="stranger@example.com") == 403
    assert get(aud="/projects/2/x") == 403 and get(iss="https://evil") == 403 and get(exp=1) == 403 and get(signer=pair()[0]) == 403
    assert c.get("/", headers={"x-goog-authenticated-user-email": "accounts.google.com:boss@example.com"}).status_code == 403
    assert isinstance(IapAuth(aud, []), IapAuth)
