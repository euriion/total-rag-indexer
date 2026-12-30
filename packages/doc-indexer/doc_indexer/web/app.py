"""색인 관리 화면. 서버에서 HTML 을 만들고, 바깥 주소에서는 아무것도 불러오지 않는다."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

import psycopg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..config import Config, ConfigError, Secret
from ..jobs import Jobs
from ..managed import ENV_PREFIX, TYPES, Draft, InputError, Sources, draft_config, read_form, with_managed
from ..probe import probe
from . import cron
from .auth import COOKIE, User, create_auth
from .queries import PAGE, Queries

log = logging.getLogger("doc_indexer")
HERE = Path(__file__).parent

# 이름: (글자, 모양)
STATUS = {
    "pending": ("대기", "wait"), "processing": ("처리 중", "run"), "indexed": ("색인됨", "ok"), "empty": ("글 없음", "mute"),
    "failed": ("실패", "bad"), "unsupported": ("지원 안 함", "mute"), "deleting": ("삭제 예정", "wait"), "deleted": ("삭제됨", "mute"),
    "queued": ("줄 서 있음", "wait"), "running": ("실행 중", "run"), "succeeded": ("성공", "ok"), "warning": ("확인 필요", "warn"),
    "cancelled": ("취소됨", "mute"), "skipped": ("건너뜀", "mute"), "abandoned": ("중단됨", "warn"), "retry": ("재시도 대기", "wait"),
}
STAGE = {"start": "준비", "fetch": "가져오기", "convert": "변환", "parse": "파싱", "chunk": "청킹", "embed": "임베딩", "store": "저장",
         "cleanup": "옛 청크 정리", "delete": "삭제"}
TRIGGER = {"schedule": "스케줄", "manual": "직접", "retry": "재시도"}
ACTION = {"index": "색인", "delete": "삭제", "unchanged": "내용 같음"}
DONE = {
    "source": "저장소를 저장했습니다.", "source-on": "저장소를 켰습니다.", "source-off": "저장소를 껐습니다. 이미 색인된 문서는 그대로 검색됩니다.",
    "source-deleted": "저장소를 지웠습니다. 다음 실행이 그 문서를 색인에서 지웁니다.", "adopted": "이제 화면에서 관리합니다. 설정 파일에서는 지워도 됩니다.",
    "schedule": "스케줄을 저장했습니다.", "schedule-on": "스케줄을 다시 켰습니다.", "schedule-off": "스케줄을 멈췄습니다.",
    "schedule-deleted": "스케줄을 지웠습니다.", "started": "실행을 줄 세웠습니다.", "cancel": "취소를 요청했습니다. 처리 중인 문서는 마저 끝냅니다.",
    "none": "다시 처리할 수 있는 문서가 없습니다.",
}


def _seconds(v: float | None) -> str:
    if v is None:
        return "-"
    if v < 10:
        return f"{v:.1f}초"
    m, s = divmod(round(v), 60)
    h, m = divmod(m, 60)
    return f"{h}시간 {m}분" if h else f"{m}분 {s}초" if m else f"{s}초"


def _size(v: int | None) -> str:
    if v is None:
        return "-"
    n = float(v)
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def create_app(config: Config) -> FastAPI:
    auth, sources = create_auth(config), Sources(config)
    jobs, queries = Jobs(config.dsn, config.index), Queries(config.dsn, config.index)
    zone = ZoneInfo(config.scheduler.timezone)
    try:
        sources.rows()
        queries.scheduler()
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn) as e:
        raise ConfigError("상태 DB 가 준비되지 않았습니다. init 을 (새 버전으로 바꿨다면 한 번 더) 실행하세요") from e

    pages = Jinja2Templates(HERE / "templates")
    env = pages.env
    env.trim_blocks = env.lstrip_blocks = True
    env.filters.update(
        dt=lambda v, f="%m-%d %H:%M": v.astimezone(zone).strftime(f) if v else "-", sec=_seconds, size=_size,
        n=lambda v: f"{v:,}" if v is not None else "-", stage=lambda v: STAGE.get(v, v or "-"),
        steps=lambda d: sorted(d.items(), key=lambda kv: list(STAGE).index(kv[0]) if kv[0] in STAGE else 99), cron=cron.describe,
        q=lambda v: quote(str(v), safe=""))
    env.globals.update(STATUS=STATUS, TRIGGER=TRIGGER, ACTION=ACTION, TYPES=TYPES, DAYS=cron.DAYS, ENV_PREFIX=ENV_PREFIX, index=config.index,
                       has_login=auth.has_login, zone_name=config.scheduler.timezone, engine=config.parser.engine,
                       version=str(int((HERE / "static" / "app.css").stat().st_mtime + (HERE / "static" / "app.js").stat().st_mtime)))

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    # -- 공통 --------------------------------------------------------------
    @app.middleware("http")
    async def guard(request: Request, call_next):
        # 다른 사이트가 로그인한 사람의 브라우저로 요청을 보내게 하는 것(CSRF)을 막는다.
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin", "")
            if not origin or urlsplit(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("다른 사이트에서 온 요청이라 거절했습니다", 403)
        response = await call_next(request)
        response.headers.update({
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
                                       "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"})
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    class LoginNeeded(Exception):
        pass

    @app.exception_handler(LoginNeeded)
    def to_login(request: Request, _):
        if not auth.has_login:
            return PlainTextResponse("이 앱을 볼 권한이 없습니다. 관리자에게 요청하세요.", 403)
        if request.method != "GET" or request.headers.get("x-live"):
            return PlainTextResponse("다시 로그인하세요", 401)
        here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login" + (f"?{urlencode({'next': here})}" if here != "/" else ""), 303)

    def user(request: Request) -> User:
        if (u := auth.authenticate(request)) is None:
            raise LoginNeeded
        request.state.user = u
        return u

    def admin(request: Request, u: User = Depends(user)) -> User:
        if not u.admin:
            raise HTTPException(403, "보기 권한만 있습니다. 바꾸려면 관리자 권한이 필요합니다.")
        return u

    async def read(request: Request) -> FormData:
        return await request.form(max_files=0)

    def page(request: Request, name: str, code: int = 200, **ctx: Any) -> HTMLResponse:
        return pages.TemplateResponse(request, name, {
            "user": getattr(request.state, "user", None), "notice": DONE.get(request.query_params.get("done", "")), **ctx}, code)

    def go(path: str, done: str | None = None) -> RedirectResponse:
        return RedirectResponse(path + (("&" if "?" in path else "?") + f"done={done}" if done else ""), 303)

    @app.exception_handler(StarletteHTTPException)
    def http_error(request: Request, e: StarletteHTTPException):
        return page(request, "error.html", e.status_code, message="없는 화면입니다." if e.status_code == 404 else e.detail)

    @app.exception_handler(ConfigError)
    def config_error(request: Request, e: ConfigError):
        return page(request, "error.html", 400, message=str(e))

    @app.exception_handler(psycopg.OperationalError)
    def db_error(request: Request, e: psycopg.OperationalError):
        log.error("상태 DB 오류: %s", config.redact(str(e)))
        return page(request, "error.html", 503, message="상태 DB 에 접속하지 못했습니다. 잠시 뒤 다시 여세요.")

    @app.get("/healthz")
    def health():
        return PlainTextResponse("ok")

    # -- 로그인 -------------------------------------------------------------
    def local(request: Request) -> bool:
        return request.url.hostname in ("localhost", "127.0.0.1", "::1")

    def safe_next(value: Any) -> str:
        # 브라우저는 주소 속 탭·줄바꿈을 빼고 \ 를 / 로 읽으므로, 그런 글자가 있으면 쓰지 않는다.
        s = str(value or "/")
        return s if s.startswith("/") and not s.startswith("//") and "\\" not in s and s.isprintable() else "/"

    if auth.has_login:
        @app.get("/login")
        def login_page(request: Request, next: str = "/"):
            return page(request, "login.html", next=safe_next(next), empty=not auth.users.list())

        @app.post("/login")
        def login(request: Request, form: FormData = Depends(read)):
            token = auth.users.login(str(form.get("name") or ""), str(form.get("password") or "")[:1024], config.web.session_hours)
            if token is None:
                return page(request, "login.html", 401, next=safe_next(form.get("next")), empty=False,
                            error="이름이나 비밀번호가 맞지 않습니다. 여러 번 틀리면 1분 동안 로그인할 수 없습니다.")
            r = go(safe_next(form.get("next")))
            r.set_cookie(COOKIE, token, max_age=config.web.session_hours * 3600, httponly=True, samesite="lax",
                         secure=config.web.secure_cookies and not local(request))
            return r

        @app.post("/logout")
        def logout(request: Request):
            if token := request.cookies.get(COOKIE):
                auth.users.logout(token)
            r = go("/login")
            r.delete_cookie(COOKIE)
            return r

    view = APIRouter(dependencies=[Depends(user)])
    edit = APIRouter(dependencies=[Depends(admin)])

    # -- 현황 --------------------------------------------------------------
    def with_progress(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for j in rows:
            out = j["result"].get("outcomes") or {}
            j["done"] = sum(v for k, v in out.items() if k in ("indexed", "empty", "failed", "deleted"))
            j["failed"] = out.get("failed", 0)
            j["left"] = queries.remaining(j) if j["status"] == "running" else 0
        return rows

    @view.get("/")
    def home(request: Request):
        return page(request, "home.html", counts=queries.counts(), sched=queries.scheduler(), processing=queries.processing(),
                    waiting=queries.waiting(), failures=queries.failures(), parsers=queries.parsers(),
                    jobs=with_progress(queries.jobs(open_only=True)), recent=with_progress(queries.jobs(limit=5)),
                    schedules=[s for s in queries.schedules() if s["enabled"]][:5], poll=config.scheduler.poll_seconds)

    # -- 문서 --------------------------------------------------------------
    @view.get("/documents")
    def documents(request: Request, status: str = "", source: str = "", q: str = "", page_no: int = 1):
        page_no = max(1, page_no)
        rows, total = queries.documents(status, source, q, page_no)
        names = sorted({s.name for s in config.sources} | {r["name"] for r in sources.rows()} | set(queries.source_stats()))
        return page(request, "documents.html", rows=rows, total=total, status=status, source=source, q=q, page_no=page_no,
                    last=max(1, -(-total // PAGE)), names=names, filters=urlencode({"status": status, "source": source, "q": q}))

    @view.get("/documents/{doc_id}")
    def document(request: Request, doc_id: str):
        d, runs = queries.document(doc_id)
        if d is None:
            raise HTTPException(404)
        latest = next((r for r in runs if r["parser"]), None)
        return page(request, "document.html", d=d, runs=runs, latest=latest, link=urlsplit(d["uri"]).scheme in ("http", "https"))

    @edit.post("/documents/reprocess")
    def reprocess(request: Request, form: FormData = Depends(read)):
        if form.get("all"):
            ids = queries.document_ids(*(str(form.get(k) or "") for k in ("status", "source", "q")))
        else:
            ids = [str(v) for v in form.getlist("doc")]
        n, job = jobs.reprocess(ids, request.state.user.name)
        return go(f"/jobs/{job}", "started") if n else go("/documents", "none")

    # -- 저장소 -------------------------------------------------------------
    @view.get("/sources")
    def source_list(request: Request):
        rows = sources.rows()
        managed = {r["name"] for r in rows}
        fixed = [{"name": s.name, "type": s.type, "options": s.options, "enabled": True, "fixed": True, "can_adopt": s.type in TYPES}
                 for s in config.sources if s.name not in managed]
        stats = queries.source_stats()
        return page(request, "sources.html", rows=rows + fixed, stats=stats,
                    gone=[(n, s) for n, s in stats.items() if n not in managed | {f["name"] for f in fixed} and s["total"]])

    def source_form(request: Request, type: str, old: dict | None, form: Any = None, error: InputError | None = None):
        return page(request, "source_form.html", 400 if error else 200, type=type, spec=TYPES[type], old=old, form=form or {}, error=error,
                    vault=sources.vault.ready, key_env=config.secret_key_env)

    def existing(name: str) -> dict[str, Any]:
        if (row := sources.get(name)) is None:
            raise HTTPException(404)
        return row

    @edit.get("/sources/new")
    def source_new(request: Request, type: str = ""):
        if type not in TYPES:
            return page(request, "source_types.html", local_ok=bool(config.web.local_roots))
        return source_form(request, type, None)

    @edit.get("/sources/edit")
    def source_edit(request: Request, name: str):
        row = existing(name)
        return source_form(request, row["type"], row)

    def draft(form: FormData) -> tuple[Draft, dict[str, Any] | None]:
        old = existing(str(form["original"])) if form.get("original") else None
        return read_form(config, form, old), old

    @edit.post("/sources/save")
    def source_save(request: Request, form: FormData = Depends(read)):
        type_ = str(form.get("type") or "")
        try:
            d, old = draft(form)
            (sources.update if old else sources.create)(d, request.state.user.name)
        except InputError as e:
            if type_ not in TYPES:
                raise
            return source_form(request, type_, existing(str(form["original"])) if form.get("original") else None, form, e)
        return go("/sources", "source")

    def check(sc: Any) -> tuple[bool, str]:
        ok, detail = probe(sc)
        known = with_managed(config)  # 오류 글에 비밀 값이 섞여 나올 수 있다
        known.secrets += [str(v).strip() for v in sc.options.values() if isinstance(v, Secret)]
        return ok, known.redact(detail)

    @edit.post("/sources/test")
    def source_test(form: FormData = Depends(read)):
        """저장하지 않은 입력을 시험한다."""
        try:
            d, _ = draft(form)
            ok, detail = check(draft_config(sources.vault, d))
        except ConfigError as e:
            ok, detail = False, str(e)
        return JSONResponse({"ok": ok, "detail": detail})

    @edit.post("/sources/check")
    def source_check(form: FormData = Depends(read)):
        """저장된 저장소를 시험하고 결과를 남긴다."""
        row = existing(str(form.get("name")))
        try:
            d = Draft(row["name"], row["type"], row["options"], row["secrets"], {}, row["include"], row["exclude"])
            ok, detail = check(draft_config(sources.vault, d))
        except ConfigError as e:
            ok, detail = False, str(e)
        sources.record_test(row["name"], ok, detail)
        return JSONResponse({"ok": ok, "detail": detail})

    @edit.post("/sources/host-key")
    def source_host_key(form: FormData = Depends(read)):
        from ..sources.sftp import fetch_host_key

        try:
            key, fingerprint = fetch_host_key(str(form.get("host") or "").strip(), int(str(form.get("port") or 22)))
        except Exception as e:
            return JSONResponse({"ok": False, "detail": f"서버 키를 가져오지 못했습니다: {type(e).__name__}: {e}"[:300]})
        return JSONResponse({"ok": True, "key": key, "detail": f"지문 {fingerprint} — 서버 관리자에게 이 값이 맞는지 확인하세요."})

    @edit.post("/sources/toggle")
    def source_toggle(request: Request, form: FormData = Depends(read)):
        on = form.get("enabled") == "1"
        sources.set_enabled(existing(str(form.get("name")))["name"], on, request.state.user.name)
        return go("/sources", "source-on" if on else "source-off")

    @edit.post("/sources/adopt")
    def source_adopt(request: Request, form: FormData = Depends(read)):
        sources.adopt(str(form.get("name")), request.state.user.name)
        return go("/sources", "adopted")

    @edit.post("/sources/run")
    def source_run(request: Request, form: FormData = Depends(read)):
        name = str(form.get("name"))
        if name not in {s.name for s in with_managed(config).sources}:
            raise ConfigError("꺼져 있거나 없는 저장소입니다")
        return go(f"/jobs/{jobs.start(name, [name], request.state.user.name)}", "started")

    @edit.get("/sources/delete")
    def source_delete_page(request: Request, name: str):
        row = existing(name)
        return page(request, "source_delete.html", row=row, stat=queries.source_stats().get(name))

    @edit.post("/sources/delete")
    def source_delete(request: Request, form: FormData = Depends(read)):
        name = existing(str(form.get("name")))["name"]
        if str(form.get("confirm") or "").strip() != name:
            return page(request, "source_delete.html", 400, row=existing(name), stat=queries.source_stats().get(name), error="이름이 다릅니다")
        if sources.delete(name, request.state.user.name):
            jobs.start(f"{name} 문서 삭제", [name], request.state.user.name, kind="work")
        return go("/sources", "source-deleted")

    # -- 스케줄 -------------------------------------------------------------
    @view.get("/schedules")
    def schedule_list(request: Request):
        return page(request, "schedules.html", rows=queries.schedules(), sched=queries.scheduler())

    def schedule_form(request: Request, old: dict | None, form: Any = None, error: InputError | None = None):
        names = [s.name for s in config.sources] + [r["name"] for r in sources.rows()]
        if form is not None:
            values = {**cron.parse("0 2 * * *"), **dict(form), "days": form.getlist("days")}
            picked = None if form.get("scope") != "some" else form.getlist("sources")
        else:
            values = cron.parse(old["cron"] if old else "0 2 * * *") | {
                "name": old["name"] if old else "", "timezone": old["timezone"] if old else config.scheduler.timezone}
            picked = old["sources"] if old else None
        return page(request, "schedule_form.html", 400 if error else 200, old=old, v=values, picked=picked, error=error, names=sorted(set(names)))

    def schedule_or_404(id: Any) -> dict[str, Any]:
        if not str(id).isascii() or not str(id).isdigit() or (s := queries.schedule(int(id))) is None:
            raise HTTPException(404)
        return s

    @edit.get("/schedules/new")
    def schedule_new(request: Request):
        return schedule_form(request, None)

    @edit.get("/schedules/{id}/edit")
    def schedule_edit(request: Request, id: str):
        return schedule_form(request, schedule_or_404(id))

    @edit.post("/schedules/save")
    def schedule_save(request: Request, form: FormData = Depends(read)):
        old = schedule_or_404(form["id"]) if form.get("id") else None
        try:
            jobs.save_schedule(old["id"] if old else None, str(form.get("name") or "")[:100],
                               [str(s) for s in form.getlist("sources")] if form.get("scope") == "some" else None,
                               cron.build(form, [str(d) for d in form.getlist("days")]), str(form.get("timezone") or "").strip(),
                               request.state.user.name)
        except InputError as e:
            return schedule_form(request, old, form, e)
        return go("/schedules", "schedule")

    @edit.post("/schedules/{id}/toggle")
    def schedule_toggle(request: Request, id: str, form: FormData = Depends(read)):
        on = form.get("enabled") == "1"
        jobs.set_schedule_enabled(schedule_or_404(id)["id"], on, request.state.user.name)
        return go("/schedules", "schedule-on" if on else "schedule-off")

    @edit.post("/schedules/{id}/delete")
    def schedule_delete(request: Request, id: str):
        jobs.delete_schedule(schedule_or_404(id)["id"], request.state.user.name)
        return go("/schedules", "schedule-deleted")

    @edit.post("/schedules/{id}/run")
    def schedule_run(request: Request, id: str):
        s = schedule_or_404(id)
        return go(f"/jobs/{jobs.start(s['name'], s['sources'], request.state.user.name)}", "started")

    # -- 실행 --------------------------------------------------------------
    @view.get("/jobs")
    def job_list(request: Request, page_no: int = 1, schedule: int | None = None):
        page_no = max(1, page_no)
        rows = with_progress(queries.jobs(page_no, schedule=schedule))
        return page(request, "jobs.html", rows=rows, page_no=page_no, more=len(rows) == PAGE, schedule=queries.schedule(schedule) if schedule else None)

    @edit.post("/jobs/start")
    def job_start(request: Request):
        return go(f"/jobs/{jobs.start('전체 저장소', None, request.state.user.name)}", "started")

    def job_or_404(id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        j, runs = queries.job(id)
        if j is None:
            raise HTTPException(404)
        return j, runs

    @view.get("/jobs/{id}")
    def job(request: Request, id: str):
        j, runs = job_or_404(id)
        return page(request, "job.html", j=with_progress([j])[0], runs=runs, sched=queries.scheduler())

    @edit.post("/jobs/{id}/cancel")
    def job_cancel(request: Request, id: str):
        jobs.cancel(str(job_or_404(id)[0]["id"]), request.state.user.name)
        return go(f"/jobs/{id}", "cancel")

    @edit.post("/jobs/{id}/allow-delete")
    def job_allow_delete(request: Request, id: str):
        blocked = [n for n, s in job_or_404(id)[0]["result"].get("sources", {}).items() if s.get("blocked")]
        if not blocked:
            raise ConfigError("지우기를 막아 둔 저장소가 없습니다")
        return go(f"/jobs/{jobs.start(', '.join(blocked), blocked, request.state.user.name, allow_mass_delete=True)}", "started")

    @view.get("/audit")
    def audit_list(request: Request, page_no: int = 1):
        rows = queries.audit(max(1, page_no))
        return page(request, "audit.html", rows=rows, page_no=max(1, page_no), more=len(rows) == PAGE)

    app.include_router(edit)
    app.include_router(view)
    return app
