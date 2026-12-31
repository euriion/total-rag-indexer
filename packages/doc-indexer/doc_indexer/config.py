"""설정 파일(YAML)을 읽고 이름으로 부품을 만든다."""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from functools import cached_property
from importlib import import_module, metadata
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from .model import Embedder, Source, VectorStore

# 여기에 없는 저장소는 설정의 type 에 "패키지.모듈:클래스" 를 적으면 된다.
PLUGINS = {
    "source": {
        "local": "doc_indexer.sources.local:LocalSource",
        "gcs": "doc_indexer.sources.gcs:GCSSource",
        "gdrive": "doc_indexer.sources.gdrive:GoogleDriveSource",
        "sftp": "doc_indexer.sources.sftp:SFTPSource",
        "s3": "doc_indexer.sources.s3:S3Source",
        "azure": "doc_indexer.sources.azure:AzureBlobSource",
    },
    "embedder": {
        "gemini": "doc_indexer.embedders.gemini:GeminiEmbedder",
        "gemma": "doc_indexer.embedders.gemma:GemmaEmbedder",
    },
    "store": {
        "bigquery": "doc_indexer.stores.bigquery:BigQueryStore",
        "firestore": "doc_indexer.stores.firestore:FirestoreStore",
        "weaviate": "doc_indexer.stores.weaviate:WeaviateStore",
    },
}

SUPPORTED_EXT = {
    ".pdf", ".pptx", ".xlsx", ".docx", ".ppt", ".xls", ".doc", ".hwpx", ".hwp", ".jpg", ".jpeg", ".png",
    ".txt", ".md", ".html", ".htm", ".pages", ".numbers", ".key",
}

_SECRET_KEY = re.compile(r"(password|passphrase|secret|token|api_?key|access_key|account_key|connection_string|dsn)", re.I)


# 이보다 낮으면 변경 추적으로 지운 글이 hwpx 청크에 들어간다.
MIN_CHUNKER = (0, 2, 1)


class ConfigError(Exception):
    pass


class Secret(str):
    """상태 DB 에서 복호화한 비밀 값. *_env 자리에 환경 변수 이름 대신 넣으면 env() 가 그대로 돌려준다."""

    def __repr__(self) -> str:
        return "'***'"


def chunker_version() -> str:
    try:
        version = metadata.version("layout-chunker")
    except metadata.PackageNotFoundError as e:
        raise ConfigError("layout-chunker 가 설치되어 있지 않습니다") from e
    if tuple(int(n) for n in re.findall(r"\d+", version)[:3]) < MIN_CHUNKER:
        raise ConfigError(f"layout-chunker {version} 은(는) 오래되었습니다. {'.'.join(map(str, MIN_CHUNKER))} 이상을 설치하세요")
    return version


@dataclass(frozen=True)
class ParserConfig:
    engine: str = "paddle"
    engine_options: dict[str, Any] = field(default_factory=dict)
    chunk_size: int = 500
    include_ancestor_headings: bool = True
    merge_below: int = 100
    converter: str = "total_rag_indexer.convert:convert_file"


@dataclass(frozen=True)
class WorkerConfig:
    lease_seconds: int = 300  # 작업자가 죽으면 이 시간 뒤 다른 작업자가 이어받는다
    max_attempts: int = 3
    retry_seconds: int = 60  # 실패할 때마다 두 배로 늘어난다
    max_document_seconds: int = 3600
    stop_after_failures: int = 5  # 임베딩·저장 단계가 연속으로 이만큼 실패하면 서비스 장애로 보고 멈춘다


@dataclass(frozen=True)
class SchedulerConfig:
    timezone: str = "Asia/Seoul"  # 새 스케줄의 기본 시간대이자 화면에 보이는 시각의 시간대
    poll_seconds: int = 10  # scheduler 명령이 새 일을 확인하는 간격
    concurrency: int = 1  # 동시에 돌릴 실행 수. 하나마다 파서와 임베딩 모델을 메모리에 올린다


@dataclass(frozen=True)
class WebConfig:
    auth: str = "password"  # password, iap (Google Identity-Aware Proxy), 또는 "모듈:클래스"
    auth_options: dict[str, Any] = field(default_factory=dict)
    secure_cookies: bool = True  # HTTPS 없이 localhost 가 아닌 주소로 열 때만 끈다
    session_hours: int = 12
    local_roots: list[str] = field(default_factory=list)  # 화면에서 local 저장소로 고를 수 있는 폴더


@dataclass
class SourceConfig:
    name: str
    type: str
    include: list[str]
    exclude: list[str]
    options: dict[str, Any]
    broken: str | None = None  # 비밀 값을 풀 수 없는 등의 이유로 쓸 수 없다

    def build(self) -> Source:
        if self.broken:
            raise ConfigError(self.broken)
        return build("source", self.type, self.options)


@dataclass
class Config:
    index: str
    dsn: str
    sources: list[SourceConfig]
    parser: ParserConfig
    worker: WorkerConfig
    embedder_spec: dict[str, Any]
    store_spec: dict[str, Any]
    secrets: list[str]
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    web: WebConfig = field(default_factory=WebConfig)
    secret_key_env: str = "DOC_INDEXER_SECRET_KEY"
    disabled: list[str] = field(default_factory=list)  # 화면에서 끈 저장소. 문서는 색인에 남는다

    def build_embedder(self) -> Embedder:
        return build("embedder", **self.embedder_spec)

    def build_store(self) -> VectorStore:
        return build("store", **self.store_spec)

    @cached_property
    def parser_version(self) -> str:
        return chunker_version()

    @cached_property
    def fingerprint(self) -> str:
        """청크 내용을 바꾸는 것(청커 버전과 설정)의 지문. 달라지면 다음 scan 이 문서를 다시 색인하게 한다."""
        p = self.parser
        data = [self.parser_version, p.engine, p.engine_options, p.chunk_size, p.include_ancestor_headings, p.merge_below]
        return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]

    def redact(self, text: str) -> str:
        """오류 글에 섞인 비밀 값과 서명된 주소를 지운다."""
        for s in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(s, "***")
        text = re.sub(r"(https?://[^\s?'\"]+)\?[^\s'\"]+", r"\1?***", text)
        return re.sub(r"(\w+://)[^/\s:@]+:[^/\s@]+@", r"\1***@", text)


def load_target(target: str) -> Any:
    module, _, attr = target.partition(":")
    return getattr(import_module(module), attr)


def build(kind: str, type: str, options: dict[str, Any]) -> Any:
    target = PLUGINS[kind].get(type, type)
    if ":" not in target:
        raise ConfigError(f"모르는 {kind} 종류입니다: {type} (사용 가능: {', '.join(PLUGINS[kind])}, 또는 '모듈:클래스')")
    try:
        cls = load_target(target)
    except ModuleNotFoundError as e:
        raise ConfigError(f"{kind} '{type}' 에 필요한 패키지가 없습니다 ({e.name}). pip install 'doc-indexer[{type}]'") from e
    try:
        return cls(**options)
    except TypeError as e:
        raise ConfigError(f"{kind} '{type}' 설정이 맞지 않습니다: {e}") from e


def env(name: str | None) -> str | None:
    """*_env 옵션이 가리키는 환경 변수를 읽는다."""
    if name is None or isinstance(name, Secret):
        return name
    if not (value := os.environ.get(name)):
        raise ConfigError(f"환경 변수 {name} 이(가) 비어 있습니다")
    return value


def _check_secrets(node: Any, path: str, found: list[str]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}.{k}" if path else str(k)
            if str(k).endswith("_env"):
                if isinstance(v, str) and os.environ.get(v):
                    found.append(os.environ[v])
            elif isinstance(v, (str, int)) and _SECRET_KEY.search(str(k)):
                raise ConfigError(f"{here}: 비밀 값을 설정 파일에 적을 수 없습니다. {k}_env 에 환경 변수 이름을 적으세요")
            _check_secrets(v, here, found)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _check_secrets(v, f"{path}[{i}]", found)
    elif isinstance(node, str) and re.search(r"://[^/\s]*:[^/\s]*@", node):
        raise ConfigError(f"{path}: 주소에 비밀번호를 넣을 수 없습니다")


def _split(spec: Any, where: str) -> dict[str, Any]:
    if not isinstance(spec, dict) or "type" not in spec:
        raise ConfigError(f"{where} 에 type 이 필요합니다")
    return {"type": spec["type"], "options": {k: v for k, v in spec.items() if k != "type"}}


def load_config(path: str | Path) -> Config:
    raw = yaml.safe_load(Path(path).read_text("utf-8"))
    if not isinstance(raw, dict):
        raise ConfigError("설정 파일이 비어 있습니다")
    known = {"index", "state", "sources", "parser", "worker", "embedder", "store", "scheduler", "web"}
    if extra := set(raw) - known:
        raise ConfigError(f"모르는 설정입니다: {', '.join(sorted(extra))}")
    if missing := {"index", "state", "embedder", "store"} - set(raw):
        raise ConfigError(f"빠진 설정이 있습니다: {', '.join(sorted(missing))}")
    secrets: list[str] = []
    _check_secrets(raw, "", secrets)
    sources = []
    for i, s in enumerate(raw.get("sources") or []):
        spec = _split(s, f"sources[{i}]")
        o = spec["options"]
        if not o.get("name"):
            raise ConfigError(f"sources[{i}] 에 name 이 필요합니다")
        sources.append(SourceConfig(str(o.pop("name")), spec["type"], o.pop("include", []), o.pop("exclude", []), o))
    if len({s.name for s in sources}) != len(sources):
        raise ConfigError("sources 의 name 은 서로 달라야 합니다")
    try:
        parser = ParserConfig(**raw.get("parser") or {})
        worker = WorkerConfig(**raw.get("worker") or {})
        scheduler = SchedulerConfig(**raw.get("scheduler") or {})
        web = WebConfig(**raw.get("web") or {})
    except TypeError as e:
        raise ConfigError(f"parser, worker, scheduler, web 중 하나의 설정이 맞지 않습니다: {e}") from e
    try:
        ZoneInfo(scheduler.timezone)
    except (KeyError, ValueError) as e:
        raise ConfigError(f"모르는 시간대입니다: {scheduler.timezone}") from e
    dsn = env((raw["state"] or {}).get("dsn_env"))
    if not dsn:
        raise ConfigError("state.dsn_env 에 접속 주소를 담은 환경 변수 이름을 적으세요")
    return Config(str(raw["index"]), dsn, sources, parser, worker,
                  _split(raw["embedder"], "embedder"), _split(raw["store"], "store"), secrets,
                  scheduler, web, (raw["state"] or {}).get("secret_key_env", "DOC_INDEXER_SECRET_KEY"))
