CREATE SCHEMA IF NOT EXISTS doc_indexer;

-- 색인 하나에는 한 가지 임베딩 모델과 차원만 담는다.
CREATE TABLE IF NOT EXISTS doc_indexer.indexes (
    name         text PRIMARY KEY,
    embed_model  text NOT NULL,
    dimension    int  NOT NULL,
    store_target text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

-- 문서의 지금 상태. 문서마다 한 줄.
-- status: pending, processing, indexed, empty(글이 없음), failed, unsupported, deleting, deleted
CREATE TABLE IF NOT EXISTS doc_indexer.documents (
    index_name      text NOT NULL REFERENCES doc_indexer.indexes(name),
    doc_id          text NOT NULL,
    source          text NOT NULL,
    key             text NOT NULL,
    name            text NOT NULL,
    uri             text NOT NULL,
    extra           jsonb NOT NULL DEFAULT '{}',
    size            bigint,
    modified_at     timestamptz,
    status          text NOT NULL,
    wanted          boolean NOT NULL DEFAULT true,  -- false 면 벡터를 지워야 한다
    listed_version  text NOT NULL,                  -- 저장소에 지금 있는 버전
    wanted_config   text NOT NULL,                  -- 적용해야 할 청킹 설정의 지문
    indexed_version text,                           -- 색인된 버전
    indexed_config  text,
    content_sha256  text,
    active_run      uuid,                           -- 벡터 저장소에서 유효한 실행
    chunk_count     int,
    indexed_at      timestamptz,
    attempts        int NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_run       uuid,                           -- 지금 처리 중인 실행. 이 값이 다르면 결과를 쓸 수 없다
    lease_until     timestamptz,
    last_error      text,
    last_scan       uuid,
    first_seen_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (index_name, doc_id)
);
CREATE INDEX IF NOT EXISTS documents_queue ON doc_indexer.documents (index_name, next_attempt_at)
    WHERE status IN ('pending', 'deleting', 'processing');

-- 처리 이력. 시도할 때마다 한 줄.
-- action: index, delete, unchanged(내용이 같아 건너뜀) / status: running, succeeded, failed, abandoned
CREATE TABLE IF NOT EXISTS doc_indexer.runs (
    run_id         uuid PRIMARY KEY,
    index_name     text NOT NULL,
    doc_id         text NOT NULL,
    action         text NOT NULL,
    status         text NOT NULL,
    attempt        int  NOT NULL,
    worker         text NOT NULL,
    version        text NOT NULL,
    config         text NOT NULL,
    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    seconds        double precision,
    step_seconds   jsonb NOT NULL DEFAULT '{}',     -- fetch, convert, parse, chunk, embed, store, cleanup
    converter      text,
    parser         text,
    parser_version text,                            -- layout-chunker 버전
    parse_detail   jsonb,                           -- 쪽마다 어떤 엔진이 왜 처리했는지
    warnings       jsonb NOT NULL DEFAULT '[]',
    content_sha256 text,
    size           bigint,
    page_count     int,
    review_pages   int,                             -- 글자 인식이 의심스러워 확인이 필요한 쪽 수
    chunk_count    int,
    token_count    int,
    embed_model    text,
    dimension      int,
    has_vectors    boolean NOT NULL DEFAULT false,  -- 벡터 저장소에 이 실행의 벡터가 있을 수 있다
    error_stage    text,
    error_type     text,
    error          text,
    FOREIGN KEY (index_name, doc_id) REFERENCES doc_indexer.documents (index_name, doc_id)
);
ALTER TABLE doc_indexer.runs ADD COLUMN IF NOT EXISTS parser_version text;
CREATE INDEX IF NOT EXISTS runs_by_doc ON doc_indexer.runs (index_name, doc_id, started_at DESC);
CREATE INDEX IF NOT EXISTS runs_with_vectors ON doc_indexer.runs (index_name, doc_id) WHERE has_vectors;
ALTER TABLE doc_indexer.runs ADD COLUMN IF NOT EXISTS stage text;     -- 지금 하고 있는 단계
ALTER TABLE doc_indexer.runs ADD COLUMN IF NOT EXISTS job_id uuid;    -- 어느 실행(jobs)이 처리했는지. 명령으로 돌리면 비어 있다
CREATE INDEX IF NOT EXISTS runs_by_job ON doc_indexer.runs (job_id) WHERE job_id IS NOT NULL;

-- 화면에서 관리하는 입력 저장소. 설정 파일의 sources 와 합쳐 쓰고, 이름이 같으면 이쪽을 쓴다.
CREATE TABLE IF NOT EXISTS doc_indexer.managed_sources (
    index_name  text NOT NULL,
    name        text NOT NULL,
    type        text NOT NULL,
    options     jsonb NOT NULL DEFAULT '{}',        -- 비밀이 아닌 값과 환경 변수 이름(*_env)
    secrets     jsonb NOT NULL DEFAULT '{}',        -- {"password_env": "암호문"}
    include     jsonb NOT NULL DEFAULT '[]',
    exclude     jsonb NOT NULL DEFAULT '[]',
    enabled     boolean NOT NULL DEFAULT true,
    tested_at   timestamptz,
    test_ok     boolean,
    test_detail text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    updated_by  text NOT NULL,
    PRIMARY KEY (index_name, name)
);

CREATE TABLE IF NOT EXISTS doc_indexer.schedules (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    index_name  text NOT NULL,
    name        text NOT NULL,
    sources     text[],                             -- NULL 이면 켜져 있는 모든 저장소
    cron        text NOT NULL,
    timezone    text NOT NULL,
    enabled     boolean NOT NULL DEFAULT true,
    next_run_at timestamptz,
    last_run_at timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    updated_by  text NOT NULL
);

-- 실행. 예약되었거나 화면에서 누른 작업 하나.
-- kind: run(목록 반영 뒤 처리), work(대기 문서만 처리) / trigger: schedule, manual, retry
-- status: queued, running, succeeded, warning(끝났지만 문제가 있음), failed, cancelled, skipped(앞 실행이 안 끝나 건너뜀)
CREATE TABLE IF NOT EXISTS doc_indexer.jobs (
    id               uuid PRIMARY KEY,
    index_name       text NOT NULL,
    kind             text NOT NULL,
    trigger          text NOT NULL,
    schedule_id      bigint REFERENCES doc_indexer.schedules(id) ON DELETE SET NULL,
    label            text NOT NULL,
    sources          text[],
    doc_ids          text[],                        -- 이 문서만 처리한다
    allow_mass_delete boolean NOT NULL DEFAULT false,
    requested_by     text NOT NULL,
    status           text NOT NULL,
    cancel_requested boolean NOT NULL DEFAULT false,
    restarts         int NOT NULL DEFAULT 0,        -- 실행기가 죽어 이어서 한 횟수
    stalls           int NOT NULL DEFAULT 0,        -- 그중 문서를 하나도 끝내지 못하고 죽은 횟수
    claimed_at       timestamptz,
    worker           text,
    lease_until      timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    started_at       timestamptz,
    finished_at      timestamptz,
    result           jsonb NOT NULL DEFAULT '{}',   -- {"sources": {이름: 목록 결과}, "outcomes": {상태: 개수}}
    error            text
);
CREATE INDEX IF NOT EXISTS jobs_recent ON doc_indexer.jobs (index_name, created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_open ON doc_indexer.jobs (index_name, created_at) WHERE status IN ('queued', 'running');

-- 실행기가 살아 있는지 화면에서 보여 주기 위한 기록
CREATE TABLE IF NOT EXISTS doc_indexer.scheduler_state (
    index_name text PRIMARY KEY,
    seen_at    timestamptz NOT NULL,
    worker     text NOT NULL,
    mode       text NOT NULL                        -- loop(계속 켜져 있음) 또는 tick(외부에서 주기적으로 부름)
);

-- 웹 화면의 사용자와 로그인
CREATE TABLE IF NOT EXISTS doc_indexer.web_users (
    name          text PRIMARY KEY,
    password_hash text NOT NULL,
    role          text NOT NULL CHECK (role IN ('admin', 'viewer')),
    failures      int NOT NULL DEFAULT 0,
    locked_until  timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS doc_indexer.web_sessions (
    token_hash text PRIMARY KEY,                    -- 쿠키 값의 해시. DB 가 새어도 로그인할 수 없다
    user_name  text NOT NULL REFERENCES doc_indexer.web_users(name) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS doc_indexer.audit (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    index_name text NOT NULL,
    at         timestamptz NOT NULL DEFAULT now(),
    actor      text NOT NULL,
    action     text NOT NULL,
    target     text NOT NULL,
    detail     text
);
CREATE INDEX IF NOT EXISTS audit_recent ON doc_indexer.audit (index_name, at DESC);
