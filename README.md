# total-rag-indexer

기업 오피스 문서를 벡터 색인용 청크로 만드는 도구입니다. 구형 문서 변환과, 상위 제목이 붙은 청크 만들기까지 됩니다.

| 입력 | 결과 | 사용하는 오픈 소스 | 라이선스 |
|---|---|---|---|
| doc, ppt, xls | docx, pptx, xlsx | [LibreOffice](https://www.libreoffice.org/) | MPL-2.0 |
| hwp | hwpx | [hwp2hwpx](https://github.com/neolord0/hwp2hwpx) (기본) | Apache-2.0 |
| hwp (기본 엔진 실패 시, HWP 3.0) | hwpx | [rhwp](https://github.com/edwardkim/rhwp) (보조) | MIT |

docx, pptx, xlsx, hwpx 는 바꾸지 않고 원본 경로를 그대로 넘깁니다. 형식은 확장자가 아니라 파일 내용으로 판단합니다.

## 사용법

LibreOffice 와 [uv](https://docs.astral.sh/uv/) 가 필요합니다. hwp 변환용 Java 는 Python 패키지(jdk4py)로 함께 설치됩니다.

```bash
uv sync
uv run total-rag-indexer convert sample-docs/hwp -o out
```

Python 코드에서는 이렇게 씁니다.

```python
from total_rag_indexer.convert import convert_file

result = convert_file("보고서.hwp", "out")
print(result.status, result.output, result.warnings)
```

`convert` 의 `out/manifest.jsonl` 에는 문서마다 한 줄씩 기록이 남습니다. `output` 이 변환된 파일입니다.

- `status`: `converted`(변환함), `passthrough`(이미 신형), `unsupported`(이 단계 대상 아님), `failed`(실패, 이유는 `error`)
- `inventory`: 결과 본문에서 센 글자, 제목, 표, 그림 수 (머리글과 바닥글은 세지 않음)
- `warnings`: 사람이 확인하면 좋은 점. 예를 들어 보조 엔진이 표를 더 많이 찾은 경우

## 청킹

```bash
uv sync --extra chunk
uv run total-rag-indexer chunk sample-docs/hwpx sample-docs/docx -o out
```

구형 문서는 먼저 변환한 뒤 나눕니다. 결과는 `out/chunks/*.jsonl` 에 한 줄에 청크 하나로, 문서별 상태와 경고는 `out/manifest.jsonl` 에 남습니다.

- `--chunk-size 500`: 청크의 최대 토큰 수(100~500)
- `--no-ancestor-headings`: 상위 제목을 붙이지 않음
- `--mode auto|fast|accurate`: pdf 와 이미지를 읽는 방식. `auto` 는 의심스러운 쪽만 PaddleOCR-VL 로 다시 읽습니다. GPU 가 없으면 다시 읽지 않고 `needs_review` 로 표시합니다.
- `--ocr-runtime paddle|onnxruntime`: OCR 모델 실행기. Intel Mac 은 PaddlePaddle 의 메모리 문제 때문에 `onnxruntime` 이 기본입니다.

토크나이저(글을 토큰으로 세는 파일)와 OCR 모델은 처음 쓸 때 내려받습니다. 위치는 `LAYOUT_CHUNKER_TOKENIZER`(토크나이저 파일)와 `PADDLE_PDX_CACHE_HOME`(OCR 모델 폴더)으로 바꿀 수 있습니다. 이 폴더에는 `.cache/gemma3.spiece.model` 과 `.cache/paddlex` 에 받아 두었습니다.

## 관리 화면 (이 Mac)

데이터 소스, 진행 상황, 스케줄을 관리하는 웹앱입니다. [Postgres.app](https://postgresapp.com/) 19 와 임베딩 모델 `onnx-community/embeddinggemma-2-ONNX` 가 필요하며, 이 Mac 에는 둘 다 있습니다.

```bash
uv sync --extra indexer
./webapp.sh start        # DB, 화면, 스케줄러를 켭니다. http://127.0.0.1:8080
./webapp.sh admin 이름   # 관리자 만들기 (처음 한 번, 비밀번호 12자 이상)
./webapp.sh stop         # 모두 끕니다. 색인한 내용은 남습니다
```

`status`, `logs` 로 상태와 기록을 보고, `./webapp.sh cmd search "질문"` 으로 검색해 볼 수 있습니다. Mac 을 다시 켠 뒤에는 `start` 를 다시 실행해야 합니다.

- 설정은 `doc-indexer.local.yaml` 입니다. '서버 폴더' 로 고를 수 있는 곳은 `web.local_roots` 에 적습니다.
- DB, 키, 모델, 로그는 `~/Library/Application Support/total-rag-indexer/` 에 있습니다. `secret.key` 를 잃으면 화면에서 저장한 비밀 값을 풀 수 없습니다.
- 임베딩과 벡터 저장소가 모두 이 컴퓨터 안에서 돕니다. 벡터 저장소는 써 보기용이라 문서가 많으면 느립니다.

## 폴더

- `packages/layout-chunker/`: 청킹 패키지. 고치지 않고 통째로 바꿔 끼웁니다.
- `packages/doc-indexer/`: 저장소에서 문서를 가져와 벡터 저장소까지 넣는 파이프라인과 관리 화면. PostgreSQL 이 필요하며 `uv sync --extra indexer` 로 설치합니다.

## 알아둘 점

- 암호가 걸린 문서는 변환하지 않고 `failed` 로 알립니다. 본문이 암호화된 hwpx(암호 설정, 배포용 저장)도 같습니다.
- 변환은 별도 프로세스에서 돌고 제한 시간(기본 120초, hwp2hwpx 는 최대 60초)이 지나면 끝냅니다.
- LibreOffice 는 매크로와 외부 링크를 끈 전용 프로필로 실행합니다.
- 리눅스(Cloud Run, Compute Engine)에서는 LibreOffice 를 이미지에 설치하고, 위치가 다르면 `SOFFICE_PATH` 로 지정합니다. 리눅스에서는 아직 시험하지 않았습니다.

## 개발

```bash
uv run pytest
./java/hwp2hwpx-cli/build.sh   # hwp2hwpx 실행 파일(jar)을 다시 만들 때만
```

시험용 문서는 저장소에 넣지 않았습니다. `python sample-docs/download.py` 로 원래 출처에서 받습니다. 시험용 문서의 출처와 이용 조건은 `sample-docs/SOURCES.csv` 에 있습니다. 샘플이 없으면 샘플을 쓰는 테스트는 건너뜁니다.

## 라이선스

Apache License 2.0 입니다. 전문은 `LICENSE` 에 있습니다. 함께 넣은 hwp2hwpx 와 한자 음 자료의 출처와 조건은 각 폴더의 `NOTICE.txt` 에 있고, 시험용 문서의 권리는 원저작자에게 있습니다.
