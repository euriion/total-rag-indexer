# 작업 기록: 색인 파이프라인

## 2026-12-29

### 만든 것
입력 저장소 → 상태 DB → 변환·파싱·청킹 → 임베딩 → 벡터 저장소로 이어지는 Python 패키지 `doc-indexer` 0.1.0.

### 정한 것과 이유
- 상태 DB 는 PostgreSQL. 잠금 기능으로 여러 작업자를 안전하게 나눌 수 있어 대기열을 따로 두지 않아도 되고, 이력을 SQL 로 조회할 수 있다. 서울에서는 Cloud SQL 을 쓴다.
- "gemma" 는 EmbeddingGemma 2 로 해석했다(Apache-2.0, 입력 8,192토큰, 768차원, 100개 이상 언어). 이전 판 EmbeddingGemma 300M 은 2,048토큰에 Gemma 라이선스다.
- Gemini 임베딩은 Google 이 처리 위치를 미국과 EU 만 약속하므로 `location` 에 기본값을 두지 않았다.
- 두 모델 모두 768차원을 기본으로 했다. 세 벡터 저장소에 모두 담긴다(Firestore 상한 2048).
- BigQuery 는 스트리밍 대신 INSERT 문으로 넣는다. 스트리밍으로 넣은 행은 한동안 지울 수 없어 옛 청크가 남을 수 있다.
- 새 청크를 다 쓴 뒤 옛 청크를 지운다. 중간에 죽어도 어떤 벡터를 지워야 하는지 `runs.has_vectors` 로 안다.

### 테스트 결과
리눅스 컨테이너(vCPU 4개, GPU 없음)에서 자동 테스트 33개 통과.

| 대상 | 무엇으로 확인했나 |
|---|---|
| 상태 DB, 동시 작업자 8개, 재시도, 중단 복구, 변경, 삭제 | 실제 PostgreSQL 16 |
| Weaviate | 실제 서버 1.34 |
| Firestore | Google 에뮬레이터 |
| BigQuery | 문장을 DuckDB 로 옮겨 실행한 대역. **실제 BigQuery 에서는 실행하지 않음** |
| GCS, S3, Azure Blob | 로컬 대역 서버(fake-gcs-server, moto, Azurite) |
| SFTP | 실제 OpenSSH 서버 |
| Google Drive | 가짜 응답. **실제 Drive 에는 접속하지 않음** |
| Gemini 임베딩 | 가짜 서버로 요청 모양만 확인. **실제 호출 없음** |
| EmbeddingGemma 2 | 실제 모델 |

샘플 문서 결과:
- hwpx 8개를 EmbeddingGemma 2 로 색인(청크 258개). 청크 하나에 약 0.7초, 가장 큰 문서(청크 210개)는 156초.
- 문서 표현을 바꿔 쓴 질문 12개(한국어 10, 영어 2)가 모두 맞는 문서를 1위로 찾음. 주제가 서로 다른 문서 8개뿐이라 쉬운 시험이며, 비슷한 사내 규정이 많을 때의 품질은 따로 재야 한다.
- GCS 대역 서버 → 상태 DB → layout-chunker 0.2.0 → Weaviate 경로로 hwpx 8개와 PDF 1개를 처음부터 끝까지 실행(이 경로의 임베딩은 시험용). 11쪽 PDF 는 PP-StructureV3 로 57초.
- 이어서 원본 하나를 바꾸고 하나를 지운 뒤 다시 실행하니 그 문서만 다시 색인되고, 지운 문서의 벡터는 없어짐.
- PaddleOCR-VL 로 다시 읽는 쪽이 있는 문서와 docx, pptx, xlsx 는 이 파이프라인에서 돌려 보지 않았다.

### 확인하지 못한 것
- `total-chunker` 변환기와의 연결은 README 에 적힌 모양(`status`, `output`, `error`, `warnings`)대로 만들었고 실제 변환기로는 시험하지 않았다. `runs.converter` 에는 변환기가 `engine` 을 돌려주면 그 이름이, 아니면 `total_chunker` 가 남는다.
- Cloud Run 과 Compute Engine 에 배포해 보지 않았다. 컨테이너 이미지도 아직 없다.
- GPU 에서 돌려 보지 않았다.

## 2026-12-29 (2차)

- `layout-chunker` 0.2.1 로 옮겼다. 0.2.0 은 변경 추적으로 지운 글을 hwpx 청크에 넣는 문제가 있어 0.2.1 보다 낮으면 실행을 거부한다.
- 전에는 청커 버전이 바뀌어도 원본이 그대로면 다시 색인하지 않았다. 이제 버전을 설정 지문에 넣어 다음 `scan` 이 다시 대기시킨다.
- `runs.parser_version` 을 더했고, 파서가 알린 내용(`warnings`)을 `history` 에서도 보여 준다.
- 0.2.0 으로 만든 상태 DB 에서 확인: 원본이 그대로인 8개가 모두 다시 대기했고, 그중 3개를 0.2.1 과 EmbeddingGemma 2 로 다시 색인했다.
- 상태 DB 와 처리 흐름 시험 25개 통과. 저장소 연결 코드는 바뀌지 않아 연결 시험은 다시 돌리지 않았다.

## 2026-12-30: 관리 화면과 스케줄러 (0.2.0)

### 만든 것
- `web`: 데이터 소스, 진행 현황, 문서, 스케줄, 실행 기록, 변경 기록 화면. FastAPI 와 서버에서 만든 HTML 이라 따로 빌드할 것이 없다.
- `scheduler` / `tick`: 스케줄을 때맞춰 실행으로 만들고 돌리는 실행기.
- `user`, `gen-key`: 화면 사용자와 암호화 키.

### 기존 코드에서 바뀐 것
- `schema.sql`: 표 7개(`managed_sources`, `schedules`, `jobs`, `scheduler_state`, `web_users`, `web_sessions`, `audit`)와 `runs` 의 열 2개(`stage`, `job_id`) 추가. **`init` 을 한 번 더 실행해야 한다.** 기존 자료는 그대로다.
- `config.py`: `sources` 를 생략할 수 있고 `scheduler`, `web`, `state.secret_key_env` 가 생겼다.
- `pipeline.py`, `state.py`: 저장소나 문서를 골라 처리, 단계 기록, 실행과의 연결, 중간에 멈추기. 꺼진 저장소의 문서는 잡지 않는다.
- `sources/sftp.py`: 서버 키와 개인 키를 파일 대신 값으로도 받는다.
- 기존 명령(`scan`, `work`, `run` 등)의 사용법은 같고, 화면에서 추가한 저장소도 함께 처리한다.

### 정한 것과 이유
- 스케줄을 웹 프로세스 안에 두지 않았다. Cloud Run 은 요청이 없으면 멈출 수 있어 시각을 놓친다. 언제 무엇을 돌릴지는 상태 DB 에 두고 실행기를 나눴다.
- 비밀 값은 Fernet 으로 암호화해 DB 에 둔다. Google Secret Manager 는 Google Cloud 밖에서 쓰기 어려워 기본으로 삼지 않았다.
- 로그인은 이름과 비밀번호가 기본이고 IAP 로 바꿀 수 있다. 사용자가 정하지 않은 부분이다.

### 테스트 결과
리눅스 컨테이너, 실제 PostgreSQL 16. 자동 테스트 64개 통과(관리 화면 10, 스케줄과 실행 29, 기존 처리 흐름 25).
- 확인한 것: 놓친 스케줄 한 번만 실행, 스케줄러 6개 동시 실행에도 한 번만, 겹친 실행 건너뛰기, 프로세스가 죽은 실행 잇기, 취소, 대량 삭제 막기, 비밀 값이 DB·화면·로그에 드러나지 않음, 모든 화면의 로그인과 권한, 다른 사이트에서 온 요청 거절.
- 진짜 OpenSSH 서버에 화면에서 넣는 값만으로 접속했고, 서버 키가 다르면 거절했다.
- 브라우저(Chrome)로 S3 대역 서버(moto)를 추가하고 접속 시험, 스케줄 등록, 실행, 진행 확인까지 했다. hwpx 8개 색인, PDF 1개는 이 환경에 PDF 파서를 설치하지 않아 실패로 표시되었다(실패 화면 확인용). 이때 임베딩과 벡터 저장소는 시험용이다.

### 확인하지 못한 것
- 실제 GCS, Google Drive, Azure, AWS 에 화면으로 접속하는 것.
- 실제 IAP. 직접 만든 키로 서명한 요청으로만 확인했다.
- Cloud Run, Compute Engine 배포. 컨테이너 이미지는 아직 없다.
- Safari, Firefox.
- 저장소 연결 시험(`test_connectors.py`)은 다시 돌리지 않았다. 바뀐 연결 코드는 SFTP 뿐이고 위에서 따로 확인했다.

## 2026-12-30: Mac 의 한글 파일 이름 (0.2.1)

- Mac 은 파일 이름의 한글을 자모로 풀어(NFD) 저장한다. 그래서 화면에서 친 포함·제외 조건과 이름 찾기, `history`, `requeue --name` 이 한글 파일을 찾지 못했다. Mac 에서 GCS 나 SFTP 로 올린 파일도 같을 수 있다.
- 조건은 양쪽을 합친 글자(NFC)로 바꿔 비교하고, 문서 이름은 NFC 로 저장한다. 원본을 가져올 때 쓰는 `key` 는 그대로 둔다. 테스트 1개를 더했다.
- PostgreSQL 19 가 있는 Mac 에서 처리 흐름 26개, 화면 10개, 스케줄 28개 통과. `test_sftp_with_pasted_keys` 는 `/run/sshd` 를 만들 수 없어 Mac 에서는 실패한다.
- 0.2.1 로 합치며 다시 확인: 리눅스, PostgreSQL 16, layout-chunker 0.3.0 에서 처리 흐름 26개, 화면 10개, 스케줄 29개 통과. SFTP 키 시험은 root 가 아니어도 돌게 고쳤다(Mac 에서는 아직 돌려 보지 않음).
- `local_index.py`(PostgreSQL 벡터 저장)와 8비트 EmbeddingGemma 2 는 total-chunker 쪽 부품이고 설정의 `type: 모듈:클래스` 로 붙으므로 이 패키지에 넣지 않았다.
