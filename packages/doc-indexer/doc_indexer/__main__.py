"""python -m doc_indexer -c config.yaml run"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys

import psycopg

from .config import Config, ConfigError, load_config
from .managed import with_managed
from .parsing import DocumentParser
from .pipeline import ServiceDown, Worker, prepare, scan, search
from .state import State


def _scan(cfg: Config, state: State, allow: bool) -> int:
    r = scan(cfg, state, allow)
    print(f"목록 {r.listed}개: 새 문서 {r.new}, 처리 대기 {r.queued}, 삭제 예정 {r.deleted}")
    for e in r.errors:
        print(f"오류: {e}", file=sys.stderr)
    return 1 if r.errors else 0


def _work(cfg: Config, state: State, embedder, store, limit: int | None) -> int:
    counts = Worker(cfg, state, DocumentParser(cfg.parser), embedder, store).run(limit)
    print("처리 결과: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "대기 중인 문서 없음"))
    if n := state.summary()["other_config"]:
        print(f"다른 청커 버전이나 설정으로 등록된 문서 {n}개는 처리하지 않았습니다. 이 설정으로 처리하려면 scan 을 먼저 실행하세요", file=sys.stderr)
    return 0


def _status(state: State, as_json: bool) -> None:
    s = state.summary()
    if as_json:
        print(json.dumps(s, ensure_ascii=False, default=str))
        return
    print("문서 상태: " + (", ".join(f"{k} {v}" for k, v in s["status"].items()) or "없음"))
    for p in s["parsers"]:
        print(f"  파서 {p['parser']}: 문서 {p['docs']}개, {p['pages'] or '-'}쪽, 평균 {p['avg_seconds']}초"
              + (f", 확인이 필요한 쪽 {p['review_pages']}" if p["review_pages"] else ""))
    for f in s["failed"]:
        print(f"  실패 [{f['source']}] {f['name']}: {f['last_error']}")


def _history(state: State, pattern: str | None, limit: int, as_json: bool) -> None:
    for r in state.history(f"%{pattern}%" if pattern else None, limit):
        if as_json:
            print(json.dumps(r, ensure_ascii=False, default=str))
            continue
        steps = " ".join(f"{k}={v}" for k, v in (r["step_seconds"] or {}).items())
        print(f"{r['started_at'].astimezone():%Y-%m-%d %H:%M:%S} {r['name']} {r['action']}/{r['status']} "
              f"{r['seconds'] or 0:.1f}초 파서={r['parser'] or '-'} ({r['parser_version'] or '-'}) 청크={r['chunk_count'] if r['chunk_count'] is not None else '-'} [{steps}]"
              + (f" 오류({r['error_stage']}): {r['error']}" if r["error"] else ""))
        for w in r["warnings"] or []:
            print(f"    알림: {w}")


def _user(cfg: Config, a: argparse.Namespace) -> int:
    from .web.auth import Users

    users = Users(cfg.dsn)
    if a.action == "list":
        for u in users.list():
            print(f"{u['name']}\t{u['role']}")
        return 0
    if not a.name:
        raise ConfigError("사용자 이름을 적으세요")
    if a.action == "remove":
        done = users.remove(a.name)
    else:
        if sys.stdin.isatty():
            pw = getpass.getpass("비밀번호 (12자 이상): ")
            if pw != getpass.getpass("한 번 더: "):
                raise ConfigError("비밀번호가 서로 다릅니다")
        else:
            pw = sys.stdin.readline().rstrip("\n")
        done = users.add(a.name, pw, a.role) if a.action == "add" else users.set_password(a.name, pw)
    if not done:
        raise ConfigError("이미 있는 사용자입니다" if a.action == "add" else "없는 사용자입니다")
    print("완료")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="doc-indexer")
    p.add_argument("-c", "--config", required=True)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="상태 DB 와 벡터 저장 위치를 만든다")
    sub.add_parser("check", help="설정과 접속을 확인하고 글이 어디로 전송되는지 보여 준다")
    for name, text in (("run", "scan 뒤에 work"), ("scan", "저장소 목록을 상태 DB 에 반영"), ("work", "대기 중인 문서를 처리")):
        s = sub.add_parser(name, help=text)
        if name != "work":
            s.add_argument("--allow-mass-delete", action="store_true", help="문서 절반 이상이 사라져도 색인에서 지운다")
        if name != "scan":
            s.add_argument("--limit", type=int, help="이만큼만 처리하고 끝낸다")
    s = sub.add_parser("status", help="문서 상태 요약")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("history", help="처리 이력 (시각, 걸린 시간, 파싱 방식, 오류)")
    s.add_argument("pattern", nargs="?")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("requeue", help="문서를 처음부터 다시 처리하게 한다")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--failed", action="store_true")
    g.add_argument("--name", help="파일 이름이나 경로의 일부")
    g.add_argument("--needs-review", action="store_true", help="글자 인식이 의심스러운 쪽이 있는 문서")
    g.add_argument("--all", action="store_true")
    s = sub.add_parser("search", help="색인을 확인하는 검색")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=5)
    sub.add_parser("scheduler", help="계속 켜 두고 스케줄과 실행을 처리한다")
    sub.add_parser("tick", help="때가 된 스케줄과 줄 선 실행을 처리하고 끝낸다. Cloud Scheduler 로 주기적으로 부른다")
    s = sub.add_parser("run-job")  # 스케줄러가 부른다
    s.add_argument("id")
    s.add_argument("--worker", required=True)
    s = sub.add_parser("web", help="관리 화면을 연다")
    s.add_argument("--host", default="127.0.0.1", help="컨테이너에서는 0.0.0.0")
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    s = sub.add_parser("user", help="관리 화면의 사용자")
    s.add_argument("action", choices=("add", "password", "remove", "list"))
    s.add_argument("name", nargs="?")
    s.add_argument("--role", choices=("admin", "viewer"), default="viewer", help="viewer 는 보기만 할 수 있다")
    sub.add_parser("gen-key", help="비밀 값을 암호화할 키를 만든다")
    a = p.parse_args()
    if a.cmd == "gen-key":
        from cryptography.fernet import Fernet

        print(Fernet.generate_key().decode())
        return

    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    logging.getLogger("doc_indexer").setLevel(logging.INFO)
    cfg = store = None
    try:
        cfg = load_config(a.config)
        code = 0
        if a.cmd == "user":
            sys.exit(_user(cfg, a))
        if a.cmd in ("scheduler", "tick", "run-job"):
            from .jobs import Scheduler, execute

            if a.cmd == "run-job":
                sys.exit(execute(cfg, a.id, a.worker))
            Scheduler(a.config, "tick" if a.cmd == "tick" else "loop").run()
            return
        if a.cmd == "web":
            import uvicorn

            from .web.app import create_app

            uvicorn.run(create_app(cfg), host=a.host, port=a.port, server_header=False, proxy_headers=False)
            return
        if a.cmd != "init":
            cfg = with_managed(cfg)
        if a.cmd in ("status", "history", "requeue", "scan"):  # 임베딩 모델을 읽지 않아도 되는 명령
            state = State(cfg)
            if a.cmd == "status":
                _status(state, a.json)
            elif a.cmd == "history":
                _history(state, a.pattern, a.limit, a.json)
            elif a.cmd == "scan":
                code = _scan(cfg, state, a.allow_mass_delete)
            else:
                n = state.requeue("failed" if a.failed else None, f"%{a.name}%" if a.name else None, a.needs_review)
                print(f"{n}개를 다시 대기시켰습니다")
        else:
            state, embedder, store = prepare(cfg, create=a.cmd == "init")
            if a.cmd == "init":
                print(f"준비됨: {store.target} ({embedder.model}, {embedder.dimension}차원)")
            elif a.cmd == "check":
                print(f"임베딩: {embedder.destination}\n벡터 저장소: {store.destination}\n파서: {cfg.parser.engine} {cfg.parser.engine_options or ''}")
                for sc in cfg.sources:
                    print(f"입력 {sc.name}: {'문서 있음' if next(iter(sc.build().list()), None) else '문서 없음'}")
            elif a.cmd == "search":
                for h in search(state, embedder, store, a.query, a.limit):
                    where = f"{h.name}" + (f" {h.page_start}쪽" if h.page_start else "")
                    print(f"[{h.distance:.3f}] {where}\n{h.text}\n")
            else:
                if a.cmd == "run":
                    code = _scan(cfg, state, a.allow_mass_delete)
                code = _work(cfg, state, embedder, store, a.limit) or code
        sys.exit(code)
    except (ConfigError, ServiceDown) as e:
        sys.exit(f"오류: {e}")
    except psycopg.Error as e:
        sys.exit(f"상태 DB 오류: {cfg.redact(str(e)) if cfg else type(e).__name__}")
    finally:
        if close := getattr(store, "close", None):
            close()


if __name__ == "__main__":
    main()
