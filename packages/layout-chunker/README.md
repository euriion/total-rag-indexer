# layout-chunker

문서를 제목 계층이 살아 있는 구조로 읽고, 청크마다 상위 제목을 붙여 주는 Python 패키지입니다.
Gemini Agent Search 의 레이아웃 기반 청킹(`chunkSize`, `includeAncestorHeadings`)과 같은 역할을 합니다.

```bash
pip install -e '.[office,paddle]'          # Document AI 도 쓰려면 documentai 추가
python -m layout_chunker 규정.docx > chunks.jsonl
python -m layout_chunker --outline 규정.pdf  # 인식한 제목 계층만 확인
```

```python
from layout_chunker import ChunkConfig, chunk_file

for c in chunk_file("규정.pdf", ChunkConfig(chunk_size=500, include_ancestor_headings=True)):
    print(c.headings, c.page_start, c.text)   # text 를 임베딩하면 됩니다
```

## 형식별 처리

| 형식 | 읽는 도구 | 라이선스 |
|---|---|---|
| pdf, jpg, png | PaddleOCR: PP-StructureV3 + PaddleOCR-VL (기본) 또는 Document AI (선택) | Apache-2.0 / 유료 |
| docx, pptx, xlsx, html, md, pages, numbers, key | Docling | MIT |
| hwpx, txt | 자체 구현 | |
| doc, ppt, xls, hwp | 먼저 신형으로 변환해야 합니다 | |

PDF 에 글자가 들어 있으면 문단 글은 OCR 결과 대신 PDF 의 글자를 씁니다. 표도 칸 위치가 맞으면 PDF 의 글자로 채웁니다.

변경 추적이 남은 docx 와 hwpx 는 모두 적용한 최종본으로 읽습니다. 지운 글, 표, 각주는 청크에 넣지 않고 뺀 곳의 수를 `Document.warnings` 에 남깁니다. hwp 를 변환한 hwpx 는 변환 도구가 삭제 표시를 옮기지 않으면 여기서 가려낼 수 없습니다.

### 표

- **병합된 칸**: 글을 칸마다 되풀이하지 않습니다. 세로 병합의 짧은 글(40자 이하)은 행이 나뉘어도 뜻이 남도록 행마다 적고, 하위 머리글이 있는 머리글은 열마다 적습니다. 모든 열을 병합한 맨 위 제목 줄은 표 밖의 글로 뺍니다. 원래 같은 값이 나란히 있는 칸은 그대로 둡니다.
- **PDF 의 숫자 표**: 표 모델의 결과를 PDF 안의 글자 위치와 줄마다 맞춰 봅니다. 숫자가 다른 행과 섞였으면 글자 위치로 행을 다시 만들고, 그래도 맞지 않으면 `needs_review` 를 표시합니다. 차트로 잘못 분류된 숫자 표도 표로 읽습니다.
- **스캔의 숫자 표**: PDF 글자 대신 OCR 이 읽은 줄의 위치와 맞춰 봅니다. OCR 이 숫자 자체를 틀리게 읽은 것은 알아내지 못합니다.
- 엑셀의 숨긴 시트는 읽지 않고 `Document.warnings` 에 이름을 남깁니다.

### 한자가 섞인 옛 문서

스캔에서 한국어 모델이 비워 둔 자리가 있으면 한자 모델(PP-OCRv6 small)로 그 줄을 한 번 더 읽고, 글자마다 위치와 신뢰도를 견줘 합칩니다. 한자 모델은 처음 필요할 때 내려받습니다. 한자가 없는 줄은 그대로 두며, `hanja=False` 로 끌 수 있습니다. 관보처럼 테두리와 단 사이의 줄이 있는 쪽을 레이아웃 모델이 통째로 표로 보면, 줄을 따라 나눈 구역마다 다시 읽습니다.

- 1963년 관보로 재 보니 본문 글자의 1~4%가 틀렸습니다. 사람 이름과 지명은 원문을 확인해야 합니다.
- 청크에서는 한자 뒤에 한글 음을 괄호로 붙입니다: `江陵市` 는 `江陵市(강릉시)`. 한글로 검색해도 찾을 수 있게 하려는 것이며, 토큰 상한은 음까지 넣어 지킵니다. 제목과 표에도 붙이고, `개정(改正)` 처럼 음이 이미 있는 곳과 중국어, 일본어 문서에는 붙이지 않습니다. `parse` 가 돌려주는 `Document` 는 원문 그대로입니다. 끄려면 `ChunkConfig(hanja_readings=False)` 를 씁니다.
- 음은 사전으로 정하므로 사람 이름이나 음이 여럿인 글자는 틀릴 수 있고, OCR 이 틀리게 읽은 한자는 음도 틀립니다.
- 세로로 쓴 문서는 지원하지 않습니다.
- 한글과 한자가 섞인 스캔은 `needs_review` 여도 PaddleOCR-VL 로 바꾸지 않습니다. 시험한 쪽에서 더 많이 틀렸기 때문입니다.

## 옵션

| 옵션 | 기본값 | 설명 |
|---|---|---|
| `chunk_size` | 500 | 100~500. 상위 제목까지 포함한 상한이며 어떤 청크도 넘지 않습니다 |
| `include_ancestor_headings` | True | Agent Search 의 기본값은 꺼짐입니다 |
| `merge_below` | 100 | 이보다 작은 절은 같은 상위 제목 아래의 다음 절과 합칩니다. 0 이면 끕니다 |
| `hanja_readings` | True | 한자 옆에 한글 음을 붙입니다: `江陵(강릉)` |

Google 이 공개하지 않아 이 패키지가 정한 것:

- 토큰은 Gemini 2.x 계열이 쓰는 Gemma 3 토크나이저로 셉니다. 처음 쓸 때 GitHub 에서 한 번 내려받습니다.
- 표는 행 단위로 나누고 조각마다 머리글 행을 다시 붙입니다. 한 행이 상한보다 길면 "열 이름: 값" 글로 풀어서 나눕니다.
- 상위 제목은 청크의 절반까지만 씁니다. 넘으면 맨 위 제목부터 빼며, 전체 경로는 `headings` 에 남습니다.

## 제목 단계를 정하는 순서

1. 문서가 가진 정보: Word 제목 스타일, 한글 개요, HTML/Markdown 제목, PDF 북마크
2. 번호: 편 > 장 > 절 > 관 > 조 > Ⅰ. > 1. > 1.1 > □ > 가. > 1) > 가) > (1) > (가) > ①
3. 글자 크기와 굵기

목차 제목("목차", "목 차", "차례", "Contents" 등)은 하위 제목을 받지 않습니다. 목차 항목은 "목 차" 아래 본문으로 두고, 실제 장 제목부터 다시 단계를 매깁니다.

## PP-StructureV3 와 PaddleOCR-VL 자동 선택

모든 쪽을 빠른 PP-StructureV3 로 읽고, 의심스러운 쪽만 정확한 PaddleOCR-VL 로 다시 읽어 바꿔 넣습니다.
제목 단계는 쪽을 바꿔 넣은 뒤에 문서 전체로 정하므로 계층이 끊기지 않습니다.

| `mode` | 동작 |
|---|---|
| `auto` (기본) | 의심스러운 쪽만 PaddleOCR-VL |
| `fast` | PP-StructureV3 만 |
| `accurate` | 모든 쪽을 PaddleOCR-VL. 쓸 수 없으면 오류 |

```python
engine = create_engine("paddle", mode="auto", vl_server_url="http://내-GPU-서버:8000/v1")
doc = parse("규정.pdf", engine)
for p in doc.pages:
    print(p.page, p.engine, p.reasons, p.needs_review, p.note)
```

PaddleOCR-VL 은 GPU 가 있거나 `vl_server_url` 을 준 경우에만 씁니다. 둘 다 없으면 빠른 결과를 그대로 두고 그 쪽과
거기서 나온 청크에 `needs_review` 를 표시합니다. `vl_allow_cpu=True` 로 CPU 에서도 켤 수 있지만 매우 느려 시험용입니다.
`vl_server_url` 로는 쪽 이미지가 전송되므로 직접 운영하는 서버만 지정하세요.

의심하는 기준 (`layout_chunker.quality.Thresholds`, 잠정값):

- PDF 에 글자가 있는 쪽: 그 글자 중 결과에서 빠졌거나 그림으로 처리된 비율
- 스캔: 신뢰도, 신뢰도 낮은 줄의 비율, 줄 길이에 비해 읽은 글자 수, 비어 있는 글 영역
- 스캔: OCR 이 읽은 글자 중 결과에 없는 비율
- 표: 표 구조와 칸 위치가 맞는지, 낱말이 칸에 들어맞는지
- PDF 에 글자가 있는 숫자 표: 원본의 한 줄이 결과에서도 한 행인지. 한 줄이라도 흩어지거나 섞이면 표시합니다

다시 읽은 결과도 그대로 믿지 않습니다. 더 짧거나 빠진 글자가 많으면 쓰지 않고, 표의 숫자가 PDF 글자와 다르면
`needs_review` 를 표시합니다. 명령줄에서는 `-o mode=fast`, 쪽별 기록은 `--page-report pages.jsonl` 로 남깁니다.

## Document AI

문서 원본이 지정한 리전의 Google 서버로 전송되고 호출마다 요금이 듭니다. 그래서 직접 엔진을 넘길 때만 쓰이고,
PaddleOCR 이 실패해도 자동으로 넘어가지 않으며, 리전에는 기본값이 없습니다.

```python
from layout_chunker import chunk_file, create_engine
engine = create_engine("documentai", project="프로젝트", location="리전", processor_id="프로세서 ID")
chunk_file("규정.pdf", engine=engine)
```

## 다른 엔진 붙이기

pdf 와 이미지를 읽는 엔진은 이름과 옵션만으로 바꿉니다. PaddleOCR-VL 같은 비전 모델도 `parse(path) -> Document`
하나만 구현하면 되고, 제목 단계 추론과 청킹은 모든 엔진이 함께 씁니다.

```python
register_engine("my-vlm", "my_package.engine:MyEngine")
create_engine("my-vlm", device="gpu")
```

명령줄에서는 `--engine my_package.engine:MyEngine -o device=gpu` 처럼 씁니다.

## 그림으로만 된 pptx

그림 밖의 글이 거의 없고 슬라이드의 15% 이상을 차지하는 그림이 있는 슬라이드는 그림을 OCR 로 읽습니다. `parse` 나 명령줄에 넘긴 엔진을 쓰고, 주지 않으면 PaddleOCR 을 씁니다. 따라서 `documentai` 엔진을 직접 골라 넘기면 이 그림들도 Document AI 로 전송됩니다. 이런 슬라이드가 없으면 OCR 모델을 불러오지 않습니다.

- `Document.pages` 에 슬라이드마다의 기록이 남고, 의심스러운 슬라이드의 청크에는 `needs_review` 가 붙습니다.
- 화면 캡처 속의 작고 흐린 글은 쓰지 않으며, 그 줄 수를 `PageInfo.note` 에 적습니다.
- 도식이나 만화처럼 글이 흩어진 슬라이드는 글의 순서가 뜻과 다를 수 있습니다.

## 배포할 때

- 모델과 토크나이저는 이미지를 만들 때 미리 받아 두면 실행 중 외부 접속이 필요 없습니다.
  토크나이저: `python -c "from layout_chunker.tokens import download_tokenizer as d; d()"`,
  파일 위치를 바꾸려면 `LAYOUT_CHUNKER_TOKENIZER`.
  PaddleOCR 모델: 이미지 안에서 `python -m layout_chunker 샘플.pdf` 를 한 번 실행하면 `~/.paddlex` 에 저장됩니다.
- PaddleOCR 인식 언어는 `create_engine("paddle", lang=...)` 또는 `-o lang=...` 으로 바꿉니다. 기본 `korean` 은 한국어와 영어용입니다.

  paddlepaddle 3.3.1 은 CPU 에서 레이아웃 모델 실행이 실패해 3.2.2 로 고정했습니다.
- vCPU 4개에서 쪽당 약 4~11초 걸립니다. 표가 많을수록 느립니다.

## 아직 안 되는 것

- 세로로 쓴 문서는 읽지 못합니다. 한자가 섞인 스캔은 위의 "한자가 섞인 옛 문서" 를 보세요.
- 글 위주의 표는 행과 열이 어긋날 수 있습니다. 줄마다 맞춰 보는 검사는 숫자가 한 줄에 3개 이상인 표에만 합니다.
- 바로 선 쪽 안에서 옆으로 누운 표나 줄은 기본으로는 바로 읽지 못합니다. 그런 문서는 `detect_rotation=True` 로 켭니다. 켜면 바로 선 표를 뒤집는 일이 있어 기본은 꺼짐입니다.
- 레이아웃 모델이 놓친 제목은 계층에서 빠집니다. `--outline` 으로 확인할 수 있습니다.

- docx 와 글이 있는 pptx 슬라이드에 들어 있는 그림 속 글자는 읽지 않습니다. 그림이 있으면 `Document.warnings` 에 알립니다.
- 암호가 걸린 HWPX 는 오류로 알립니다.

## 바뀐 점

- 0.5.0: 청크의 한자 옆에 한글 음을 붙입니다. 그림으로만 된 pptx 슬라이드를 OCR 로 읽습니다. 스캔의 글 덩어리에 묻힌 번호 제목과 hwpx 의 "(전략4)" 같은 제목을 찾고, "⇨" 로 시작하는 설명 줄은 제목으로 보지 않습니다. 고시 번호를 상위 제목으로 봅니다. 표 위의 "(단위 : 건, 억원)" 을 머리글로 잘못 보아 나뉜 표에서 열 이름이 사라지던 문제를 고쳤습니다.
- 0.4.0: 한글과 한자가 섞인 가로쓰기 스캔을 읽습니다. 스캔에서 놓친 줄과 숫자 표를 되살립니다. 수치를 알리는 문장이 제목으로 잡혀 여러 청크에 붙던 문제, 통계표 쪽의 제목을 놓치던 문제, 첫 열만 병합된 표에서 자료 행이 머리글로 합쳐지던 문제, 여러 행에 걸친 긴 안내문이 두 번 나오던 문제를 고쳤습니다.
- 0.3.0: PDF 통계표에서 숫자가 다른 행과 섞이던 문제, 표의 글이 빠지거나 뒤집히던 문제, 틀린 표에 `needs_review` 가 붙지 않던 문제, xlsx 와 pptx 에서 병합된 칸의 글이 되풀이되던 문제를 고쳤습니다. 숨긴 시트를 알립니다. PaddleOCR 엔진에 `detect_rotation` 옵션이 생겼습니다.
- 0.2.1: 변경 추적으로 삭제된 글이 hwpx 청크에 들어가던 문제, docx 에서 옮긴 글이 빠지고 삭제한 표 행이 빈 행으로 남던 문제, 본문 전체가 "목 차" 아래로 들어가던 문제(hwpx, pdf)를 고쳤습니다.
- 0.2.0: PP-StructureV3 와 PaddleOCR-VL 자동 선택.

## 함께 넣은 자료

한자 음은 libhangul 의 한자 사전(BSD 3-Clause)에서 뽑았습니다. 저작권 표시는 `layout_chunker/data/NOTICE.txt` 에 있습니다.
