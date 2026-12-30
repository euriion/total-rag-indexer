"""관리 화면의 로그인. 설정의 web.auth 로 고른다.

password: 상태 DB 의 사용자. iap: Google Identity-Aware Proxy 뒤에서 회사 Google 계정으로.
다른 방식은 authenticate(request) 를 가진 클래스를 만들어 "모듈:클래스" 로 적는다.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
from dataclasses import dataclass
from typing import Any, Protocol

import psycopg
from fastapi import Request
from psycopg.rows import dict_row

from ..config import Config, ConfigError, load_target

COOKIE = "doc_indexer_session"
_N, _R, _P = 2 ** 15, 8, 1
_slots = threading.Semaphore(4)  # 해시 하나가 메모리 32MB 를 쓰므로 동시에 도는 수를 묶는다


@dataclass(frozen=True)
class User:
    name: str
    role: str

    @property
    def admin(self) -> bool:
        return self.role == "admin"


class Auth(Protocol):
    has_login: bool  # 이 앱이 로그인 화면을 보여 주는가

    def authenticate(self, request: Request) -> User | None: ...


def _scrypt(password: str, salt: bytes) -> bytes:
    with _slots:
        return hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, maxmem=64 << 20)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return "$".join(base64.b64encode(b).decode() for b in (salt, _scrypt(password, salt)))


def check_password(password: str, stored: str) -> bool:
    salt, want = (base64.b64decode(p) for p in stored.split("$"))
    return hmac.compare_digest(_scrypt(password, salt), want)


_DUMMY = "$".join(base64.b64encode(b).decode() for b in (b"0" * 16, b"0" * 64))


class Users:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def _tx(self) -> psycopg.Connection:
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=15)

    def list(self) -> list[dict[str, Any]]:
        with self._tx() as c:
            return c.execute("SELECT name, role FROM doc_indexer.web_users ORDER BY name").fetchall()

    def add(self, name: str, password: str, role: str) -> bool:
        self._strong(password)
        with self._tx() as c:
            return c.execute("INSERT INTO doc_indexer.web_users (name, password_hash, role) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                             (name, hash_password(password), role)).rowcount == 1

    def set_password(self, name: str, password: str) -> bool:
        self._strong(password)
        with self._tx() as c:
            c.execute("DELETE FROM doc_indexer.web_sessions WHERE user_name=%s", (name,))
            return c.execute("UPDATE doc_indexer.web_users SET password_hash=%s, failures=0, locked_until=NULL WHERE name=%s",
                             (hash_password(password), name)).rowcount == 1

    def remove(self, name: str) -> bool:
        with self._tx() as c:
            return c.execute("DELETE FROM doc_indexer.web_users WHERE name=%s", (name,)).rowcount == 1

    @staticmethod
    def _strong(password: str) -> None:
        if len(password) < 12:
            raise ConfigError("비밀번호는 12자 이상이어야 합니다")

    def login(self, name: str, password: str, hours: int) -> str | None:
        """맞으면 새 세션 값을 돌려준다. 다섯 번 틀리면 1분 동안 막는다."""
        with self._tx() as c:
            # 확인하기 전에 먼저 세어 두어, 동시에 여러 번 넣어 제한을 피하지 못하게 한다.
            u = c.execute(
                """UPDATE doc_indexer.web_users SET failures=failures+1,
                     locked_until=CASE WHEN (failures+1) %% 5 = 0 THEN now()+interval '1 minute' ELSE locked_until END
                   WHERE name=%s AND (locked_until IS NULL OR locked_until<now()) RETURNING password_hash""", (name,)).fetchone()
        if not check_password(password, u["password_hash"] if u else _DUMMY) or u is None:
            return None
        token = secrets.token_urlsafe(32)
        with self._tx() as c:
            c.execute("UPDATE doc_indexer.web_users SET failures=0, locked_until=NULL WHERE name=%s", (name,))
            c.execute("DELETE FROM doc_indexer.web_sessions WHERE expires_at<now()")
            c.execute("INSERT INTO doc_indexer.web_sessions VALUES (%s,%s,now()+make_interval(hours=>%s))", (_digest(token), name, hours))
        return token

    def logout(self, token: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM doc_indexer.web_sessions WHERE token_hash=%s", (_digest(token),))

    def session(self, token: str) -> User | None:
        with self._tx() as c:
            r = c.execute("""SELECT u.name, u.role FROM doc_indexer.web_sessions s JOIN doc_indexer.web_users u ON u.name=s.user_name
                             WHERE s.token_hash=%s AND s.expires_at>now()""", (_digest(token),)).fetchone()
        return User(r["name"], r["role"]) if r else None


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class PasswordAuth:
    has_login = True

    def __init__(self, users: Users):
        self.users = users

    def authenticate(self, request: Request) -> User | None:
        token = request.cookies.get(COOKIE)
        return self.users.session(token) if token else None


class IapAuth:
    """IAP 가 붙인 서명된 헤더를 확인한다. 헤더의 서명을 보므로 IAP 를 거치지 않은 요청은 통과하지 못한다."""
    has_login = False
    CERTS = "https://www.gstatic.com/iap/verify/public_key"

    def __init__(self, audience: str, admins: list[str], viewers: list[str] = (), default_role: str | None = None):
        if default_role not in (None, "viewer"):
            raise ConfigError("web.auth_options.default_role 은 viewer 만 쓸 수 있습니다")
        self.audience, self.default_role = audience, default_role
        self.roles = {e.lower(): "viewer" for e in viewers} | {e.lower(): "admin" for e in admins}

    def _verify(self, token: str) -> dict[str, Any]:
        from google.auth.transport import requests
        from google.oauth2 import id_token

        return id_token.verify_token(token, requests.Request(), audience=self.audience, certs_url=self.CERTS)

    def authenticate(self, request: Request) -> User | None:
        token = request.headers.get("x-goog-iap-jwt-assertion")
        if not token:
            return None
        try:
            claims = self._verify(token)
        except Exception:
            return None
        email = str(claims.get("email") or "").lower()
        if claims.get("iss") != "https://cloud.google.com/iap" or not email:
            return None
        role = self.roles.get(email, self.default_role)
        return User(email, role) if role else None


def create_auth(config: Config) -> Auth:
    w = config.web
    try:
        if w.auth == "password":
            return PasswordAuth(Users(config.dsn), **w.auth_options)
        if w.auth == "iap":
            return IapAuth(**w.auth_options)
        if ":" in w.auth:
            return load_target(w.auth)(**w.auth_options)
    except TypeError as e:
        raise ConfigError(f"web.auth_options 가 맞지 않습니다: {e}") from e
    raise ConfigError(f"모르는 로그인 방식입니다: {w.auth} (password, iap, 또는 '모듈:클래스')")
