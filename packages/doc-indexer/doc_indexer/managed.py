"""화면에서 관리하는 입력 저장소. 비밀 값은 암호화해 상태 DB 에 두고, 다시 보여 주지 않는다."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .config import Config, ConfigError, Secret, SourceConfig

# 화면에서는 이 접두사가 붙은 환경 변수만 쓸 수 있다. 아니면 DATABASE_URL 같은 값을 남의 서버로 보내게 만들 수 있다.
ENV_PREFIX = "SOURCE_"


class InputError(ConfigError):
    """사람이 고쳐야 하는 입력. field 는 화면에서 표시할 칸."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    required: bool = False
    secret: bool = False
    multiline: bool = False
    hint: str = ""
    placeholder: str = ""
    where: bool = False  # 어느 서버로 접속하는지를 정한다. 바뀌면 저장된 비밀 값을 다시 받아야 한다


@dataclass(frozen=True)
class SourceType:
    label: str
    note: str
    fields: tuple[Field, ...]


TYPES: dict[str, SourceType] = {
    "gcs": SourceType("Google Cloud Storage", "이 앱과 실행기의 서비스 계정에 버킷 읽기 권한(Storage 객체 뷰어)을 주세요. 키는 필요 없습니다.", (
        Field("bucket", "버킷", True, placeholder="my-bucket"),
        Field("prefix", "경로 접두사", hint="비우면 버킷 전체를 읽습니다.", placeholder="규정/"),
        Field("project", "프로젝트 ID", hint="비우면 실행 환경의 프로젝트를 씁니다."))),
    "gdrive": SourceType("Google Drive", "폴더를 이 앱과 실행기의 서비스 계정 이메일에 '뷰어'로 공유하세요. 키는 필요 없습니다.", (
        Field("folder_id", "폴더", True, hint="폴더 주소를 그대로 붙여 넣어도 됩니다.", placeholder="https://drive.google.com/drive/folders/..."),)),
    "sftp": SourceType("SFTP", "비밀번호와 개인 키 중 하나를 넣으세요.", (
        Field("host", "서버 주소", True, where=True, placeholder="sftp.example.com"),
        Field("port", "포트", where=True, placeholder="22"),
        Field("username", "사용자", True),
        Field("path", "폴더", True, placeholder="/share/docs"),
        Field("host_key", "서버 키", True, multiline=True, where=True, placeholder="ssh-ed25519 AAAA...",
              hint="다른 서버가 끼어드는 것을 막습니다. 버튼으로 가져온 뒤 지문이 맞는지 서버 관리자에게 확인하세요."),
        Field("password_env", "비밀번호", secret=True),
        Field("private_key_env", "개인 키", secret=True, multiline=True),
        Field("passphrase_env", "개인 키 암호", secret=True))),
    "s3": SourceType("AWS S3", "AWS 밖에서 실행한다면 읽기 전용 액세스 키를 넣으세요. 비우면 실행 환경의 AWS 인증을 씁니다.", (
        Field("bucket", "버킷", True),
        Field("prefix", "경로 접두사", hint="비우면 버킷 전체를 읽습니다."),
        Field("region", "리전", placeholder="ap-northeast-2"),
        Field("endpoint_url", "접속 주소", where=True, hint="S3 호환 저장소일 때만 적습니다.", placeholder="https://minio.example.com"),
        Field("access_key_id_env", "액세스 키 ID", secret=True),
        Field("secret_access_key_env", "비밀 액세스 키", secret=True))),
    "azure": SourceType("Azure Blob Storage", "계정 키나 연결 문자열 중 하나를 넣으세요. 둘 다 비우면 실행 환경의 관리 ID 를 씁니다.", (
        Field("container", "컨테이너", True),
        Field("prefix", "경로 접두사", hint="비우면 컨테이너 전체를 읽습니다."),
        Field("account_url", "계정 주소", where=True, placeholder="https://myaccount.blob.core.windows.net",
              hint="연결 문자열을 넣으면 비워 두세요."),
        Field("account_key_env", "계정 키", secret=True),
        Field("connection_string_env", "연결 문자열", secret=True))),
    "local": SourceType("서버 폴더", "실행기가 도는 컴퓨터의 폴더입니다. 설정 파일의 web.local_roots 안에서만 고를 수 있습니다.", (
        Field("path", "폴더", True),)),
}


# -- 암호화 ---------------------------------------------------------------------
class Vault:
    """환경 변수의 키로 비밀 값을 암호화한다. 키를 쉼표로 여러 개 적으면 첫 번째로 암호화하고 모두로 풀어 본다."""

    def __init__(self, config: Config):
        self.env_name, self.index = config.secret_key_env, config.index

    @property
    def ready(self) -> bool:
        return bool(os.environ.get(self.env_name))

    def _fernet(self):
        from cryptography.fernet import Fernet, MultiFernet

        if not self.ready:
            raise ConfigError(f"비밀 값을 저장하려면 환경 변수 {self.env_name} 이(가) 필요합니다. 'doc-indexer gen-key' 로 만드세요")
        try:
            return MultiFernet([Fernet(k.strip()) for k in os.environ[self.env_name].split(",") if k.strip()])
        except ValueError as e:
            raise ConfigError(f"환경 변수 {self.env_name} 의 키 모양이 잘못되었습니다. 'doc-indexer gen-key' 로 만드세요") from e

    def seal(self, source: str, field: str, value: str) -> str:
        # 자리를 함께 넣어 두어, DB 에서 암호문을 다른 저장소로 옮겨 붙여도 풀리지 않는다.
        return self._fernet().encrypt(json.dumps([self.index, source, field, value]).encode()).decode()

    def open(self, source: str, field: str, token: str) -> Secret:
        from cryptography.fernet import InvalidToken

        try:
            *where, value = json.loads(self._fernet().decrypt(token.encode()))
        except InvalidToken as e:
            raise ConfigError("저장된 비밀 값을 풀 수 없습니다. 암호화 키가 바뀌었다면 비밀 값을 다시 넣으세요") from e
        if where != [self.index, source, field]:
            raise ConfigError("저장된 비밀 값이 이 저장소의 것이 아닙니다")
        return Secret(value)


# -- 입력 확인 -------------------------------------------------------------------
@dataclass
class Draft:
    """저장하거나 시험할 저장소. new_secrets 는 아직 암호화하지 않은 값이다."""
    name: str
    type: str
    options: dict[str, Any]
    kept: dict[str, str]  # 그대로 둘 암호문
    new_secrets: dict[str, str]
    include: list[str]
    exclude: list[str]


def _lines(text: str) -> list[str]:
    return [s.strip() for s in text.splitlines() if s.strip()]


def read_form(config: Config, form: Mapping[str, str], old: dict[str, Any] | None) -> Draft:
    """화면 입력을 확인한다. 비밀 칸마다 '이름.mode' 가 keep, value, env, none 중 하나로 온다."""
    get = lambda k: str(form.get(k) or "").strip()  # noqa: E731
    name, type_ = (old["name"], old["type"]) if old else (get("name"), get("type"))
    if not re.fullmatch(r"[\w][\w .\-]{0,63}", name):
        raise InputError("name", "이름은 글자, 숫자, 띄어쓰기, - _ . 로 64자까지 쓸 수 있습니다")
    if type_ not in TYPES:
        raise InputError("type", "저장소 종류를 고르세요")

    options: dict[str, Any] = {}
    kept: dict[str, str] = {}
    fresh: dict[str, str] = {}
    old_options, old_secrets = (old["options"], old["secrets"]) if old else ({}, {})
    for f in TYPES[type_].fields:
        value = get(f.name)
        if not f.secret:
            if f.required and not value:
                raise InputError(f.name, f"{f.label}을(를) 적으세요")
            if value:
                options[f.name] = _clean(config, type_, f, value)
            continue
        mode = get(f"{f.name}.mode") or "none"
        if mode == "keep" and f.name in old_secrets:
            kept[f.name] = old_secrets[f.name]
        elif mode == "keep" and f.name in old_options:
            options[f.name] = old_options[f.name]
        elif mode == "value" and value:
            fresh[f.name] = str(form[f.name]).replace("\r\n", "\n").strip("\n") + ("\n" if f.multiline else "")
        elif mode == "env" and (env_name := get(f"{f.name}.env")):
            if not re.fullmatch(ENV_PREFIX + r"\w+", env_name, re.A) and env_name != old_options.get(f.name):
                raise InputError(f.name, f"환경 변수 이름은 {ENV_PREFIX} 로 시작해야 합니다")
            options[f.name] = env_name
        elif mode in ("value", "env"):
            raise InputError(f.name, f"{f.label}을(를) 적으세요")
    if kept and any(options.get(f.name) != old_options.get(f.name) for f in TYPES[type_].fields if f.where):
        raise InputError(next(iter(kept)), "접속할 서버가 바뀌었습니다. 저장된 비밀 값이 다른 서버로 가지 않도록 비밀 값을 다시 넣으세요")

    has = set(options) | set(kept) | set(fresh)
    if type_ == "sftp" and not has & {"password_env", "private_key_env"}:
        raise InputError("password_env", "비밀번호나 개인 키를 넣으세요")
    if type_ == "s3" and ("access_key_id_env" in has) != ("secret_access_key_env" in has):
        raise InputError("access_key_id_env", "액세스 키 ID 와 비밀 액세스 키를 함께 넣으세요")
    if type_ == "azure":
        if "connection_string_env" in has and has & {"account_url", "account_key_env"}:
            raise InputError("connection_string_env", "연결 문자열을 쓰면 계정 주소와 계정 키는 비워 두세요")
        if not has & {"account_url", "connection_string_env"}:
            raise InputError("account_url", "계정 주소나 연결 문자열을 넣으세요")
        if "account_url" in has and "account_key_env" not in has and not (
                urlsplit(options["account_url"]).hostname or "").endswith(".blob.core.windows.net"):
            raise InputError("account_url", "관리 ID 로는 *.blob.core.windows.net 에만 접속할 수 있습니다")
    return Draft(name, type_, options, kept, fresh, _lines(get("include")), _lines(get("exclude")))


def _clean(config: Config, type_: str, f: Field, value: str) -> Any:
    if f.name == "port":
        if not value.isascii() or not value.isdigit() or not 0 < int(value) < 65536:
            raise InputError("port", "포트는 1에서 65535 사이의 숫자입니다")
        return int(value)
    if f.name in ("endpoint_url", "account_url"):
        try:
            u = urlsplit(value)
            bad = not u.hostname or u.username or u.password or u.query or u.fragment
        except ValueError:
            bad = True
        if bad or u.scheme not in (("https", "http") if f.name == "endpoint_url" else ("https",)):
            raise InputError(f.name, "https:// 로 시작하는 주소를 적으세요. 비밀번호나 서명을 주소에 넣을 수 없습니다")
    if f.name == "folder_id":
        if m := re.search(r"/folders/([\w-]+)", value):
            value = m[1]
        if not re.fullmatch(r"[\w-]+", value, re.A):
            raise InputError(f.name, "폴더 주소나 폴더 ID 를 적으세요")
    if f.name == "host_key":
        if not re.fullmatch(r"[\w@.-]+ [A-Za-z0-9+/=]+( .*)?", value):
            raise InputError(f.name, "'ssh-ed25519 AAAA...' 모양으로 한 줄만 적으세요")
        value = " ".join(value.split()[:2])
    if type_ == "local":
        path = Path(value).expanduser().resolve()
        if not any(path.is_relative_to(Path(r).expanduser().resolve()) for r in config.web.local_roots):
            raise InputError("path", "설정 파일의 web.local_roots 에 있는 폴더 안에서만 고를 수 있습니다")
        value = str(path)
    return value


def draft_config(vault: Vault, d: Draft) -> SourceConfig:
    secrets = {k: vault.open(d.name, k, v) for k, v in d.kept.items()} | {k: Secret(v) for k, v in d.new_secrets.items()}
    return SourceConfig(d.name, d.type, d.include, d.exclude, {**d.options, **secrets})


# -- 저장 ----------------------------------------------------------------------
class Sources:
    def __init__(self, config: Config):
        self.config, self.index, self.vault = config, config.index, Vault(config)

    def _tx(self) -> psycopg.Connection:
        return psycopg.connect(self.config.dsn, row_factory=dict_row, connect_timeout=15)

    def rows(self) -> list[dict[str, Any]]:
        with self._tx() as c:
            return c.execute("SELECT * FROM doc_indexer.managed_sources WHERE index_name=%s ORDER BY name", (self.index,)).fetchall()

    def get(self, name: str) -> dict[str, Any] | None:
        with self._tx() as c:
            return c.execute("SELECT * FROM doc_indexer.managed_sources WHERE index_name=%s AND name=%s", (self.index, name)).fetchone()

    def create(self, d: Draft, actor: str) -> None:
        if any(s.name == d.name for s in self.config.sources):
            raise InputError("name", "설정 파일에 같은 이름의 저장소가 있습니다")
        sealed = {k: self.vault.seal(d.name, k, v) for k, v in d.new_secrets.items()}
        with self._tx() as c:
            n = c.execute(
                """INSERT INTO doc_indexer.managed_sources (index_name, name, type, options, secrets, include, exclude, updated_by)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (self.index, d.name, d.type, Jsonb(d.options), Jsonb(sealed), Jsonb(d.include), Jsonb(d.exclude), actor)).rowcount
            if not n:
                raise InputError("name", "같은 이름의 저장소가 이미 있습니다")
            audit(c, self.index, actor, "저장소 추가", d.name, TYPES[d.type].label)

    def update(self, d: Draft, actor: str) -> None:
        sealed = d.kept | {k: self.vault.seal(d.name, k, v) for k, v in d.new_secrets.items()}
        with self._tx() as c:
            c.execute(
                """UPDATE doc_indexer.managed_sources SET options=%s, secrets=%s, include=%s, exclude=%s, updated_by=%s,
                     updated_at=now(), tested_at=NULL, test_ok=NULL, test_detail=NULL WHERE index_name=%s AND name=%s""",
                (Jsonb(d.options), Jsonb(sealed), Jsonb(d.include), Jsonb(d.exclude), actor, self.index, d.name))
            audit(c, self.index, actor, "저장소 수정", d.name, "비밀 값 바꿈" if d.new_secrets else None)

    def set_enabled(self, name: str, enabled: bool, actor: str) -> None:
        with self._tx() as c:
            if c.execute("UPDATE doc_indexer.managed_sources SET enabled=%s, updated_at=now(), updated_by=%s WHERE index_name=%s"
                         " AND name=%s AND enabled<>%s", (enabled, actor, self.index, name, enabled)).rowcount:
                audit(c, self.index, actor, "저장소 켬" if enabled else "저장소 끔", name)

    def record_test(self, name: str, ok: bool, detail: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE doc_indexer.managed_sources SET tested_at=now(), test_ok=%s, test_detail=%s WHERE index_name=%s AND name=%s",
                      (ok, detail, self.index, name))

    def delete(self, name: str, actor: str) -> int:
        """저장소를 지우고 그 문서를 색인에서 지우도록 표시한다. 벡터는 다음 실행이 지운다."""
        if any(s.name == name for s in self.config.sources):
            raise ConfigError("설정 파일에도 같은 이름이 있어, 지우면 설정 파일의 저장소로 되돌아갑니다. 설정 파일에서 먼저 지우세요")
        with self._tx() as c:
            c.execute("DELETE FROM doc_indexer.managed_sources WHERE index_name=%s AND name=%s", (self.index, name))
            # 벡터가 한 번도 저장되지 않은 문서도 같은 길로 정리한다.
            n = c.execute(
                """UPDATE doc_indexer.documents SET wanted=false, attempts=0, next_attempt_at=now(),
                     status=CASE WHEN status='processing' THEN status ELSE 'deleting' END
                   WHERE index_name=%s AND source=%s AND status<>'deleted'""", (self.index, name)).rowcount
            c.execute(
                """UPDATE doc_indexer.schedules SET sources=array_remove(sources, %(n)s),
                     enabled=enabled AND cardinality(array_remove(sources, %(n)s))>0
                   WHERE index_name=%(ix)s AND %(n)s=ANY(sources)""", {"n": name, "ix": self.index})
            audit(c, self.index, actor, "저장소 삭제", name, f"문서 {n}개를 색인에서 지움")
        return n

    def adopt(self, name: str, actor: str) -> None:
        """설정 파일의 저장소를 화면에서 관리하도록 옮긴다. 환경 변수 이름은 그대로 쓴다."""
        s = next((s for s in self.config.sources if s.name == name), None)
        if s is None or s.type not in TYPES:
            raise ConfigError("화면에서 관리할 수 없는 저장소입니다")
        if extra := set(s.options) - {f.name for f in TYPES[s.type].fields}:
            raise ConfigError(f"화면에서 다루지 않는 설정이 있어 옮길 수 없습니다: {', '.join(sorted(extra))}")
        with self._tx() as c:
            c.execute(
                """INSERT INTO doc_indexer.managed_sources (index_name, name, type, options, include, exclude, updated_by)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (self.index, name, s.type, Jsonb(s.options), Jsonb(s.include), Jsonb(s.exclude), actor))
            audit(c, self.index, actor, "저장소 옮김", name, "설정 파일에서 화면 관리로")


def audit(c: psycopg.Connection, index: str, actor: str, action: str, target: str, detail: str | None = None) -> None:
    c.execute("INSERT INTO doc_indexer.audit (index_name, actor, action, target, detail) VALUES (%s,%s,%s,%s,%s)",
              (index, actor, action, target, detail))


def with_managed(config: Config) -> Config:
    """설정 파일의 저장소와 화면에서 관리하는 저장소를 합친 설정을 돌려준다."""
    sources = Sources(config)
    try:
        rows = sources.rows()
    except psycopg.errors.UndefinedTable as e:
        raise ConfigError("상태 DB 가 준비되지 않았습니다. init 을 (새 버전으로 바꿨다면 한 번 더) 실행하세요") from e
    names = {r["name"] for r in rows}
    merged, secrets = [s for s in config.sources if s.name not in names], list(config.secrets)
    for r in rows:
        if not r["enabled"]:
            continue
        s = SourceConfig(r["name"], r["type"], r["include"], r["exclude"], dict(r["options"]))
        try:
            for k, v in r["secrets"].items():
                s.options[k] = sources.vault.open(s.name, k, v)
                secrets.append(str(s.options[k]).strip())
        except ConfigError as e:
            s.broken = str(e)
        secrets += [os.environ[v] for k, v in s.options.items() if k.endswith("_env") and not isinstance(v, Secret) and os.environ.get(v)]
        merged.append(s)
    return replace(config, sources=merged, secrets=secrets, disabled=[r["name"] for r in rows if not r["enabled"]])
