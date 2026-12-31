"""명령줄: total-rag-indexer convert|chunk 파일또는폴더... -o 출력폴더"""

from __future__ import annotations

import argparse
import json
import platform
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .convert import convert_file

_CONVERTIBLE = {".doc", ".ppt", ".xls", ".hwp", ".docx", ".pptx", ".xlsx", ".hwpx"}
_CHUNKABLE = _CONVERTIBLE | {".pdf", ".jpg", ".jpeg", ".png", ".txt", ".md", ".html", ".htm", ".pages", ".numbers", ".key"}


def _collect(paths: list[Path], extensions: set[str]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files += sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in extensions)
        else:
            files.append(path)
    return files


def _default_runtime() -> str:
    # Intel Mac 용 paddlepaddle 은 3.0.0 이 마지막인데, 모델을 부를 때마다 메모리를 돌려주지 않아
    # PDF 두 쪽에 25GB 까지 썼다. 이 기기에서는 같은 모델의 ONNX 판을 쓴다.
    return "onnxruntime" if sys.platform == "darwin" and platform.machine() == "x86_64" else "paddle"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="total-rag-indexer")
    commands = parser.add_subparsers(dest="command", required=True)
    convert = commands.add_parser("convert", help="doc, ppt, xls, hwp 를 docx, pptx, xlsx, hwpx 로 바꾼다")
    convert.add_argument("paths", nargs="+", type=Path, help="파일이나 폴더")
    convert.add_argument("-o", "--out", type=Path, required=True, help="결과를 둘 폴더")
    convert.add_argument("--timeout", type=float, default=120.0, help="파일 하나의 제한 시간(초)")
    convert.add_argument("--jobs", type=int, default=2, help="동시에 변환할 파일 수")

    chunk = commands.add_parser("chunk", help="문서를 상위 제목이 붙은 청크로 나눈다 (구형 문서는 먼저 변환)")
    chunk.add_argument("paths", nargs="+", type=Path, help="파일이나 폴더")
    chunk.add_argument("-o", "--out", type=Path, required=True, help="결과를 둘 폴더")
    chunk.add_argument("--timeout", type=float, default=120.0, help="파일 하나의 변환 제한 시간(초)")
    chunk.add_argument("--chunk-size", type=int, default=500, help="청크의 최대 토큰 수 (100~500)")
    chunk.add_argument("--no-ancestor-headings", action="store_true", help="청크에 상위 제목을 붙이지 않는다")
    chunk.add_argument("--mode", choices=["auto", "fast", "accurate"], default="auto",
                       help="pdf 와 이미지: auto 는 의심스러운 쪽만, accurate 는 모든 쪽을 PaddleOCR-VL 로 읽는다 (GPU 필요)")
    chunk.add_argument("--ocr-runtime", choices=["paddle", "onnxruntime"], default=_default_runtime(),
                       help="PP-StructureV3 모델을 돌리는 실행기 (기본: 이 기기에서는 %(default)s)")
    args = parser.parse_args(argv)

    missing = [str(p) for p in args.paths if not p.exists()]
    if missing:
        parser.error("없는 경로입니다: " + ", ".join(missing))
    args.out.mkdir(parents=True, exist_ok=True)
    return _convert(args) if args.command == "convert" else _chunk(args)


def _convert(args: argparse.Namespace) -> int:
    failed = 0
    # 다음 단계(레이아웃 파서, OCR)가 읽을 변환 기록. 한 줄에 문서 하나
    with open(args.out / "manifest.jsonl", "w", encoding="utf-8") as manifest:
        with ThreadPoolExecutor(args.jobs) as pool:
            files = _collect(args.paths, _CONVERTIBLE)
            for r in pool.map(lambda p: convert_file(p, args.out, args.timeout), files):
                manifest.write(json.dumps(r.to_dict(), ensure_ascii=False) + "\n")
                failed += r.status == "failed"
                detail = r.error or "; ".join(r.warnings)
                print(f"{r.status:12} {Path(r.source).name} {r.engine or ''} {detail}".rstrip())
    return 1 if failed else 0


def _chunk(args: argparse.Namespace) -> int:
    # 청킹 의존성(paddle, docling)은 크고 선택 설치라서 이 명령을 쓸 때만 불러온다
    from layout_chunker import ChunkConfig, Chunker, create_engine

    from .chunk import chunk_document

    chunker = Chunker(ChunkConfig(args.chunk_size, not args.no_ancestor_headings))
    options = {"engine": "onnxruntime"} if args.ocr_runtime == "onnxruntime" else {}
    engine = create_engine("paddle", mode=args.mode, **options)  # 모델은 pdf 나 이미지를 처음 읽을 때 올라온다
    failed = 0
    with open(args.out / "manifest.jsonl", "w", encoding="utf-8") as manifest:
        for path in _collect(args.paths, _CHUNKABLE):
            r = chunk_document(path, args.out, engine=engine, timeout=args.timeout, chunker=chunker)
            manifest.write(json.dumps(r.to_dict(), ensure_ascii=False) + "\n")
            manifest.flush()  # 오래 걸리는 작업이 중간에 끊겨도 끝난 문서의 기록은 남긴다
            failed += r.status == "failed"
            detail = r.error or "; ".join(r.warnings)
            print(f"{r.status:12} {path.name} 청크 {r.chunks}개, {r.seconds}초 {detail}".rstrip(), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
