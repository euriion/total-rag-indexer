# doc-indexer

사내 문서를 Gemini 에이전트가 찾아 쓸 수 있게 색인하는 파이프라인입니다. 원격 저장소의 문서를 가져와 청킹하고, 임베딩해서 BigQuery, Firestore 같은 벡터 저장소에 넣습니다.
프로젝트 전체의 목적과 계획은 [맨 위 README](../../README.md)에 있습니다.

파싱과 청킹은 `layout-chunker`(0.2.1 이상), 구형 문서(doc, ppt, xls, hwp) 변환은 `total-rag-indexer` 를 불러 씁니다.

```
입력 저장소 ─ scan ─▶ 상태 DB(대기열) ─ work ─▶ 가져오기 ▶ 변환 ▶ 파싱·청킹 ▶ 임베딩 ▶ 벡터 저장소 ▶ 옛 청크 삭제
```

## 시작하기

PostgreSQL 이 하나 필요합니다. `config.example.yaml` 을 복사해 고친 뒤 실행합니다.

```bash
pip install -e '../layout-chunker[office,paddle]' -e '.[gcs,gemma,bigquery]'   # 쓰는 것만 고릅니다
export DATABASE_URL=postgresql://...
doc-indexer -c config.yaml init      # 상태 DB 와 벡터 저장 위치를 만듭니다 (처음 한 번)
doc-indexer -c config.yaml check     # 접속을 확인하고 글이 어디로 전송되는지 보여 줍니다
doc-indexer -c config.yaml run       # 목록 반영(scan) 뒤 처리(work)
doc-indexer -c config.yaml search "연차휴가는 며칠인가"
```

| 명령 | 하는 일 |
|---|---|
| `scan` / `work` | 목록 반영과 처리를 따로 실행합니다. `work` 는 여러 개를 동시에 띄워도 됩니다 |
| `status` | 문서 상태, 파서별 평균 시간, 실패한 문서 |
| `history [이름]` | 언제, 얼마나 걸려, 어떤 방식으로 파싱했는지. `--json` 이면 쪽별 엔진 기록까지 |
| `requeue --failed` / `--name` / `--needs-review` / `--all` | 다시 처리하게 합니다 |

## 관리 화면

데이터 소스, 진행 상황, 스케줄을 브라우저에서 봅니다. 프로그램은 둘입니다. **화면(`web`)만 켜면 색인은 시작되지 않으므로 실행기도 켜야 합니다.**

```bash
pip install -e '.[web,s3,sftp]'                     # 쓰는 저장소를 함께 적습니다
export DOC_INDEXER_SECRET_KEY=$(doc-indexer -c config.yaml gen-key)   # 한 번 만들어 보관하고 양쪽에 같은 값을 넣습니다
doc-indexer -c config.yaml init                     # 0.1 에서 올렸어도 한 번 더
doc-indexer -c config.yaml user add 이름 --role admin # viewer 는 보기만
doc-indexer -c config.yaml web                      # http://127.0.0.1:8080
doc-indexer -c config.yaml scheduler                # 실행기. 다른 터미널에서
```

| 화면 | 할 수 있는 일 |
|---|---|
| 현황 | 상태별 문서 수, 처리 중인 문서의 단계와 시간, 최근 실패, 다음 스케줄. 5초마다 새로 고칩니다 |
| 문서 | 찾기, 단계별 시간, 쪽별 파싱 방식, 확인이 필요한 쪽, 실패 이유, 다시 처리 |
| 데이터 소스 | 추가, 수정, 접속 시험, 켜고 끄기, 삭제(문서도 색인에서 지웁니다), 지금 실행 |
| 스케줄 | 몇 분마다, 매시간, 매일, 매주, 매월, cron. 멈추기, 지금 실행 |
| 실행 기록 / 변경 기록 | 실행마다 처리한 문서와 문제, 취소 / 누가 무엇을 바꿨는지 |

실행기는 두 가지 방식 중 하나를 고릅니다. 여러 개를 띄워도 같은 스케줄이 두 번 돌지 않습니다.

| 명령 | 어울리는 곳 |
|---|---|
| `scheduler` | 계속 켜 둘 수 있는 곳: Compute Engine, Cloud Run worker pool. 죽으면 다시 띄우도록 설정하세요 |
| `tick` | 할 일만 하고 끝납니다. Cloud Run Jobs 로 만들고 Cloud Scheduler 로 5분마다 부릅니다. '지금 실행' 도 그때 시작합니다 |

- 꺼져 있던 동안 놓친 스케줄은 켜질 때 한 번만 돌립니다. 앞 실행이 안 끝났으면 그 차례는 건너뛰고 기록에 남깁니다.
- 실행마다 별도 프로세스로 돕니다. 파서가 죽어도 실행기는 살아 있고, 죽은 실행은 남은 문서부터 잇습니다.
- 실패한 문서는 재시도할 때가 되면 스케줄을 기다리지 않고 실행기가 다시 해 봅니다.
- 설정 파일의 저장소도 그대로 동작하고 화면에는 '설정 파일' 로 보입니다. '화면에서 관리하기' 로 옮길 수 있습니다.

보안:
- 비밀번호와 키는 암호화해 상태 DB 에 두고 다시 보여 주지 않습니다. 접속할 서버를 바꾸면 비밀 값을 다시 넣어야 합니다. 키를 바꿀 때는 `새키,옛키` 로 적습니다. 키를 잃으면 비밀 값을 다시 넣어야 합니다.
- 화면에서 고를 수 있는 환경 변수는 `SOURCE_` 로 시작하는 것뿐입니다.
- 로그인은 `web.auth` 로 고릅니다: `password`(기본), `iap`(회사 Google 계정, `pip install -e ".[iap]"`), 또는 직접 만든 `모듈:클래스`.
- 로컬 밖에서 열 때는 HTTPS 뒤에 두세요. 화면은 바깥 주소에서 아무것도 불러오지 않고, 문서 내용은 보여 주지 않습니다(이름, 위치, 오류만).

## 고를 수 있는 것

| 자리 | type | 비고 |
|---|---|---|
| 입력 | `gcs`, `gdrive`, `sftp`, `s3`, `azure`, `local` | Google 문서는 docx, xlsx, pptx 로 내보내 받습니다 |
| 임베딩 | `gemma` (EmbeddingGemma 2), `gemini` | |
| 벡터 저장소 | `bigquery`, `firestore`, `weaviate` | Firestore 는 2048차원까지 |

다른 것을 붙이려면 `doc_indexer/model.py` 의 `Source`, `Embedder`, `VectorStore` 모양대로 클래스를 만들고
설정의 `type` 에 `패키지.모듈:클래스` 를 적으면 됩니다. 나머지 설정은 그 클래스의 인자로 들어갑니다.

## 데이터 위치 (2026-12-29 Google 문서 기준)

| 구성 요소 | 서울(asia-northeast3) |
|---|---|
| Cloud Run, BigQuery, Firestore, Cloud SQL | 있음 |
| Gemini 임베딩 (`gemini-embedding-001`, `-2`) | 처리 위치 약속은 미국과 EU 뿐 |
| EmbeddingGemma 2 | 직접 띄우므로 실행하는 곳에서 처리 |
| Cloud Run GPU | 서울 없음 |

글을 밖으로 보내는 부품은 `location` 에 기본값이 없어 적지 않으면 실행되지 않습니다. BigQuery 와 Firestore 는
실제 위치가 설정과 다르면 멈춥니다.

## 상태 DB

PostgreSQL 을 씁니다. 여러 작업자가 같은 문서를 잡지 않게 하는 잠금(`SKIP LOCKED`)이 있어 대기열을 따로 둘 필요가 없고,
이력을 SQL 로 바로 조회할 수 있습니다. 서울에서는 Cloud SQL 로 띄우면 됩니다.

- `doc_indexer.documents`: 문서마다 한 줄. 지금 상태, 색인된 시각과 버전, 청크 수, 마지막 오류
- `doc_indexer.jobs`, `schedules`, `managed_sources`, `audit`: 실행, 스케줄, 화면에서 관리하는 저장소, 변경 기록
- `doc_indexer.runs`: 시도마다 한 줄. 단계별 시간, 변환기와 파서, 청커 버전, 쪽별 엔진과 이유(`parse_detail`), 알림(`warnings`, 예: 변경 추적으로 지운 글을 뺀 수), 임베딩 모델과 차원, 오류

```sql
-- 최근 일주일 동안 파싱 방식별 평균 시간과 실패 수
SELECT parser, count(*), avg(seconds), count(*) FILTER (WHERE status = 'failed')
FROM doc_indexer.runs WHERE started_at > now() - interval '7 days' GROUP BY 1;
```

| 상태 | 뜻 |
|---|---|
| pending / processing | 대기 / 처리 중 |
| indexed / empty | 색인됨 / 읽었지만 글이 없음 |
| failed | 정해진 횟수만큼 실패함. 이전에 색인된 판이 있으면 그대로 검색됩니다 |
| unsupported | 지원하지 않는 확장자 |
| deleting / deleted | 원본이 없어져 벡터를 지울 예정 / 지움 |

`doc-indexer` 를 새 버전으로 바꾼 뒤에는 `init` 을 한 번 더 실행하세요. 있는 자료는 그대로 두고 새 열만 더합니다.

## 동작 규칙

- 문서가 바뀌면 새 청크를 모두 쓴 뒤 옛 청크를 지웁니다. 그 사이 몇 초는 벡터 저장소에 둘 다 있을 수 있습니다.
  벡터 저장소를 직접 조회하는 프로그램이 이것도 피하려면 `run_id` 가 `documents.active_run` 인 것만 쓰면 됩니다.
- 이름과 조건은 합친 한글(NFC)로 맞춰 비교하므로 Mac 에서 온 파일도 찾습니다. 단, `prefix` 와 `path` 는 저장소에 있는 글자 그대로 비교합니다. Mac 에서 만든 한글 폴더인데 문서가 없다고 나오면 상위 폴더를 적고 포함 조건으로 고르세요.
- 날짜만 바뀌고 내용이 같으면 다시 파싱하지 않습니다. 
  `layout-chunker` 버전이나 청킹·파서 설정이 바뀌면 원본이 그대로여도 다음 `scan` 이 모든 문서를 다시 대기시킵니다.
  `scan` 과 `work` 는 같은 버전과 설정으로 실행해야 합니다. `total-rag-indexer` 만 올렸을 때는 `requeue` 로 직접 다시 처리하세요.
- 목록을 끝까지 읽지 못하면 삭제 판정을 하지 않습니다. 한 번에 10개를 넘고 절반도 넘게 사라지면 멈추고 묻습니다(`--allow-mass-delete`).
- 작업자가 죽으면 임대 시간(기본 5분) 뒤 다른 작업자가 이어받습니다. 암호가 걸린 문서처럼 다시 해도 안 되는 오류는 재시도하지 않습니다.
- 한 색인에는 한 가지 모델과 차원만 담깁니다. 바꾸려면 `index` 와 저장 위치를 새로 지정합니다.
- 설정 파일에 비밀번호나 키를 적으면 실행을 거부합니다. 오류를 DB 에 남길 때도 비밀 값을 지웁니다.

## 배포할 때

- 관리 화면은 Cloud Run 서비스로(`web --host 0.0.0.0`), 실행기는 위 표의 방식으로 띄웁니다. 문서가 많으면 같은 설정으로 `work` 를 더 띄워 나눠 처리할 수 있습니다.
- `work` 는 대기 문서가 없으면 끝납니다. 실패해 재시도를 기다리는 문서는 다음 실행이 처리합니다.
- EmbeddingGemma 2 는 vCPU 4개에서 500토큰 청크 하나에 약 0.7초 걸립니다. 모델 폴더(1.5GB)를 이미지에 넣고 `path` 로 지정하세요.
- BigQuery 에 청크가 많아지면 벡터 색인을 만듭니다. 10MB 보다 작은 표에서는 쓰이지 않습니다.
  `CREATE VECTOR INDEX chunks_idx ON 데이터세트.테이블(embedding) OPTIONS (index_type='IVF', distance_type='COSINE')`

## 아직 안 되는 것

- 원본 저장소의 열람 권한은 가져오지 않습니다. 색인을 조회할 수 있으면 모든 문서의 내용이 보입니다.
- 테넌트를 나누는 기능이 없습니다. 섞이면 안 되는 자료는 `index`, 벡터 저장 위치, 상태 DB 를 따로 두고 운영하세요. 관리 화면의 사용자는 상태 DB 하나를 함께 씁니다.
- Agent Search, Spanner 에 넣는 부품과 사내 데이터베이스 연동은 아직 없습니다.
- Google Drive 의 바로가기, 설문지, 그림은 건너뜁니다.
- 확인한 범위와 확인하지 못한 것은 `WORKLOG.md` 에 있습니다.
