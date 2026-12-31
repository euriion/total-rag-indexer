# total-rag-indexer

**기업의 사내 문서를 Google Cloud 에서 RAG 로 쓸 수 있게 만드는 색인 파이프라인입니다.**

RAG(검색 증강 생성)는 AI 가 답하기 전에 관련 자료를 먼저 찾아 읽게 하는 방식입니다. 이 프로젝트는 그 자료를 준비합니다. 사내 저장소에 있는 오피스 문서를 가져와 읽고, 뜻이 통하는 조각(청크)으로 나눠 Google Cloud 의 검색 저장소에 넣습니다. 그러면 Gemini 기반 에이전트가 질문에 답하거나 업무를 처리할 때 사내 정보를 근거로 쓸 수 있습니다.

예를 들어 직원이 "해외 출장 숙박비 한도가 얼마야?" 라고 물으면, 에이전트는 색인된 여비 규정에서 `여비 규정 > 제3장 국외 여비 > 제12조` 라는 제목이 붙은 조각을 찾아 답합니다.

## 풀려는 문제

사내 문서는 AI 에 바로 연결하기 어렵습니다.

- **옮기는 것부터 일입니다.** 보안 규정과 시스템 제약 때문에 문서가 사내 파일 서버나 여러 클라우드에 흩어져 있고, 먼저 안전하게 이관해야 합니다.
- **읽기 어려운 문서가 많습니다.** hwp, 옛 doc 와 xls, 스캔한 PDF, 병합된 표가 섞여 있습니다.
- **아무나 봐서는 안 됩니다.** 누가 묻는지 확인하고(인증), 그 사람이 볼 수 있는 문서만 찾아 주고(인가), 회사나 조직끼리 자료가 섞이지 않게(테넌트) 해야 합니다.
- **문서만으로 답할 수 없는 질문이 있습니다.** 실적이나 재고 같은 값은 사내 대형 데이터베이스에 있어 함께 연결해야 합니다.

이 프로젝트는 이관부터 파싱, 청킹, 색인, 권한, 테넌트, 데이터베이스 연동까지를 하나의 흐름으로 다루도록 설계하고 있습니다. **지금은 문서 색인까지 되고, 문서별 권한과 테넌트, 데이터베이스 연동은 아직 만들지 않았습니다.** 자세한 내용은 [지금 되는 것과 앞으로 할 것](#지금-되는-것과-앞으로-할-것)에 있습니다.

## 전체 흐름

점선은 아직 만들지 않은 부분입니다.

```mermaid
flowchart LR
    subgraph SRC[사내 자료]
        FILES[문서 저장소<br/>GCS, Google Drive, SFTP, S3, Azure]
        DB[(사내 데이터베이스)]
    end
    subgraph PIPE[total-rag-indexer]
        FETCH[가져오기] --> CONVERT[구형 문서 변환] --> PARSE[읽기, OCR] --> CHUNK[제목을 붙여 청킹] --> EMBED[임베딩]
        AUTHZ[문서별 권한, 테넌트]
    end
    subgraph STORE[검색 저장소]
        READY[BigQuery, Firestore, Weaviate]
        PLAN[Agent Search, Spanner]
    end
    FILES --> FETCH
    EMBED --> READY
    READY --> AGENT[Gemini 에이전트]
    EMBED -.-> PLAN
    PLAN -.-> AGENT
    FILES -.-> AUTHZ
    AUTHZ -.-> READY
    DB -.-> AGENT
```

## 지금 되는 것과 앞으로 할 것

| 영역 | 지금 되는 것 | 앞으로 할 것 |
|---|---|---|
| 문서 가져오기 | GCS, Google Drive, SFTP, S3, Azure Blob, 서버 폴더. 바뀐 문서만 다시 처리하고, 지운 문서는 색인에서도 삭제 | 대량 이관 절차 |
| 읽기와 변환 | hwp, hwpx, doc, docx, ppt, pptx, xls, xlsx, pdf, 이미지, html, md, txt, pages, numbers, key | 문서 안에 든 그림 속 글 |
| 청킹 | 100~500 토큰, 상위 제목 붙이기, 표 구조 유지, 한자에 한글 음 붙이기 | |
| 임베딩 | Gemini 임베딩, EmbeddingGemma 2(직접 실행) | |
| 검색 저장소 | BigQuery, Firestore, Weaviate | Agent Search, Spanner |
| 인증 | 관리 화면 로그인: 비밀번호 또는 회사 Google 계정(IAP) | 검색하는 사용자의 인증 |
| 인가 | 관리 화면의 관리자, 보기 전용 역할 | 원본 저장소의 열람 권한을 가져와 검색 결과에 적용 |
| 테넌트 | 별도 기능 없음. 설정과 저장 위치를 나눠 따로 운영 | 한 시스템 안에서 테넌트별 격리 |
| 사내 데이터베이스 | | 대형 데이터베이스와 연동 |
| 에이전트 연결 | 시험용 검색 명령. 에이전트가 저장소를 직접 조회할 수 있지만 연결 코드는 없음 | 권한을 확인하는 검색 창구 |
| 운영 | 관리 화면, 스케줄, 재시도, 처리 이력 | Cloud Run, Compute Engine 배포 구성 |

> **주의: 원본 문서의 열람 권한은 아직 색인에 반영되지 않습니다.** 색인을 조회할 수 있는 사람은 그 안의 모든 문서 내용을 볼 수 있습니다. 권한이 다른 문서를 한 색인에 넣지 마세요.

**시험한 범위**: 공개 문서 102개로 읽기와 청킹을 시험했습니다. BigQuery 는 대역(비슷하게 흉내 낸 것)으로, Firestore 는 Google 에뮬레이터로, Weaviate 는 실제 서버로 확인했습니다. Gemini 임베딩과 Google Drive 는 가짜 응답으로만 확인했습니다. 실제 Google Cloud 프로젝트와 리눅스 컨테이너에서는 아직 전체를 돌려 보지 않았습니다.

## 구성

| 폴더 | 역할 |
|---|---|
| [`packages/doc-indexer`](packages/doc-indexer/README.md) | 저장소에서 문서를 가져와 검색 저장소까지 넣는 파이프라인, 관리 화면, 스케줄러 |
| [`packages/layout-chunker`](packages/layout-chunker/README.md) | 문서 읽기, OCR, 상위 제목을 붙이는 청킹 |
| `src/total_rag_indexer` | 구형 문서 변환, 변환과 청킹의 연결, 로컬 시험용 임베딩과 저장소 |
| [`sample-docs`](sample-docs/README.md) | 시험용 문서의 출처 목록과 내려받는 스크립트 |

입력 저장소, 임베딩, 검색 저장소는 설정 파일에서 고릅니다. 정해진 모양의 클래스를 만들어 다른 것을 붙일 수도 있습니다.

## 시작하기

Python 3.11 이상, [uv](https://docs.astral.sh/uv/), [LibreOffice](https://www.libreoffice.org/) 가 필요합니다. hwp 변환용 Java 는 Python 패키지(jdk4py)로 함께 설치됩니다.

### 1. 문서를 청크로 나눠 보기

```bash
uv sync --extra chunk
python sample-docs/download.py hwpx docx      # 시험용 문서 받기
uv run total-rag-indexer chunk sample-docs/hwpx sample-docs/docx -o out
```

결과는 `out/chunks/*.jsonl` 에 한 줄에 청크 하나로, 문서별 상태와 경고는 `out/manifest.jsonl` 에 남습니다. 구형 문서는 먼저 신형으로 바꾼 뒤 나눕니다.

- `--chunk-size 500`: 청크의 최대 토큰 수(100~500)
- `--no-ancestor-headings`: 상위 제목을 붙이지 않음
- `--mode auto|fast|accurate`: pdf 와 이미지를 읽는 방식. `auto` 는 의심스러운 쪽만 PaddleOCR-VL 로 다시 읽습니다. GPU 가 없으면 다시 읽지 않고 `needs_review` 로 표시합니다.
- `--ocr-runtime paddle|onnxruntime`: OCR 모델 실행기. Intel Mac 은 PaddlePaddle 의 메모리 문제 때문에 `onnxruntime` 이 기본입니다.

토크나이저(글을 토큰으로 세는 파일)와 OCR 모델은 처음 쓸 때 내려받습니다. 위치는 `LAYOUT_CHUNKER_TOKENIZER`(토크나이저 파일)와 `PADDLE_PDX_CACHE_HOME`(OCR 모델 폴더)으로 바꿀 수 있습니다.

### 2. Google Cloud 에 색인하기

상태를 기록할 PostgreSQL(예: Cloud SQL)이 필요합니다. [`config.example.yaml`](packages/doc-indexer/config.example.yaml) 을 복사해 입력 저장소, 임베딩, 검색 저장소를 고른 뒤 실행합니다.

```bash
uv sync --extra indexer
uv pip install -e 'packages/doc-indexer[gemini,bigquery]'   # 쓰는 임베딩과 저장소
export DATABASE_URL=postgresql://...
uv run --no-sync doc-indexer -c config.yaml init      # 처음 한 번
uv run --no-sync doc-indexer -c config.yaml check     # 접속 확인, 글이 어디로 전송되는지 표시
uv run --no-sync doc-indexer -c config.yaml run       # 색인
uv run --no-sync doc-indexer -c config.yaml search "연차휴가는 며칠인가"
```

글을 밖으로 보내는 부품은 처리 위치(`location`)를 적지 않으면 실행되지 않습니다. 비밀번호와 키는 설정 파일에 적을 수 없고 환경 변수로 넣습니다. 관리 화면, 배포 방식, 리전별 제약은 [doc-indexer 문서](packages/doc-indexer/README.md)에 있습니다.

### 3. Mac 한 대에서 관리 화면까지 써 보기

Google Cloud 없이 임베딩과 검색 저장소까지 모두 이 컴퓨터 안에서 돌려 보는 방법입니다. [Postgres.app](https://postgresapp.com/) 19 가 필요합니다. 임베딩 모델 `onnx-community/embeddinggemma-2-ONNX` 도 받아 `doc-indexer.local.yaml` 의 `embedder.path` 위치에 두어야 합니다.

```bash
uv sync --extra indexer
./webapp.sh start        # DB, 화면, 스케줄러를 켭니다. http://127.0.0.1:8080
./webapp.sh admin 이름   # 관리자 만들기 (처음 한 번, 비밀번호 12자 이상)
./webapp.sh cmd search "질문"
./webapp.sh stop         # 모두 끕니다. 색인한 내용은 남습니다
```

- 화면과 DB 는 이 컴퓨터에서만 접속할 수 있습니다. Mac 을 다시 켠 뒤에는 `start` 를 다시 실행합니다.
- 설정은 `doc-indexer.local.yaml` 입니다. '서버 폴더' 로 고를 수 있는 곳은 `web.local_roots` 에 적습니다.
- DB, 키, 모델, 로그는 `~/Library/Application Support/total-rag-indexer/` 에 있습니다. `secret.key` 를 잃으면 화면에서 저장한 비밀 값을 풀 수 없습니다.
- 이 구성의 벡터 저장소는 써 보기용이라 문서가 많으면 느립니다.

## 구형 문서 변환

| 입력 | 결과 | 사용하는 오픈 소스 | 라이선스 |
|---|---|---|---|
| doc, ppt, xls | docx, pptx, xlsx | [LibreOffice](https://www.libreoffice.org/) | MPL-2.0 |
| hwp | hwpx | [hwp2hwpx](https://github.com/neolord0/hwp2hwpx) (기본) | Apache-2.0 |
| hwp (기본 엔진 실패 시, HWP 3.0) | hwpx | [rhwp](https://github.com/edwardkim/rhwp) (보조) | MIT |

docx, pptx, xlsx, hwpx 는 바꾸지 않고 원본 경로를 그대로 넘깁니다. 형식은 확장자가 아니라 파일 내용으로 판단합니다. 변환만 따로 할 수도 있습니다.

```bash
uv run total-rag-indexer convert sample-docs/hwp -o out
```

```python
from total_rag_indexer.convert import convert_file

result = convert_file("보고서.hwp", "out")
print(result.status, result.output, result.warnings)
```

`out/manifest.jsonl` 에는 문서마다 한 줄씩 기록이 남습니다. `output` 이 변환된 파일입니다.

- `status`: `converted`(변환함), `passthrough`(이미 신형), `unsupported`(이 단계 대상 아님), `failed`(실패, 이유는 `error`)
- `inventory`: 결과 본문에서 센 글자, 제목, 표, 그림 수 (머리글과 바닥글은 세지 않음)
- `warnings`: 사람이 확인하면 좋은 점. 예를 들어 보조 엔진이 표를 더 많이 찾은 경우

알아둘 점:

- 암호가 걸린 문서는 변환하지 않고 `failed` 로 알립니다. 본문이 암호화된 hwpx(암호 설정, 배포용 저장)도 같습니다.
- 변환은 별도 프로세스에서 돌고 제한 시간(기본 120초, hwp2hwpx 는 최대 60초)이 지나면 끝냅니다.
- LibreOffice 는 매크로와 외부 링크를 끈 전용 프로필로 실행합니다. 리눅스에서 위치가 다르면 `SOFFICE_PATH` 로 지정합니다.

## 개발

```bash
python sample-docs/download.py   # 시험용 문서. 없으면 이것을 쓰는 테스트는 건너뜁니다
uv run pytest tests
./java/hwp2hwpx-cli/build.sh     # hwp2hwpx 실행 파일(jar)을 다시 만들 때만
```

시험용 문서는 저장소에 넣지 않았습니다. 출처와 이용 조건은 [`sample-docs/SOURCES.csv`](sample-docs/SOURCES.csv) 에 있습니다.

## 라이선스

Apache License 2.0 입니다. 전문은 `LICENSE` 에 있습니다. 함께 넣은 hwp2hwpx 와 한자 음 자료의 출처와 조건은 각 폴더의 `NOTICE.txt` 에 있고, 시험용 문서의 권리는 원저작자에게 있습니다.
