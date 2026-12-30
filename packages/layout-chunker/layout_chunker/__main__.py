"""python -m layout_chunker 문서.pdf > chunks.jsonl"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict

from .chunker import ChunkConfig, Chunker
from .engines import create_engine
from .pipeline import parse


def main() -> None:
    p = argparse.ArgumentParser(prog="layout_chunker")
    p.add_argument("files", nargs="+")
    p.add_argument("--chunk-size", type=int, default=500)
    p.add_argument("--no-ancestor-headings", action="store_true")
    p.add_argument("--merge-below", type=int, default=100)
    p.add_argument("--outline", action="store_true", help="청크 대신 인식한 제목 계층을 출력")
    p.add_argument("--engine", default="paddle", help="pdf 와 이미지를 읽는 엔진: paddle, paddle-vl, documentai, 또는 '모듈:클래스'")
    p.add_argument("-o", "--engine-option", action="append", default=[], metavar="이름=값",
                   help="엔진 옵션. 예: -o mode=fast, -o lang=japan, -o device=gpu, -o project=... -o location=... -o processor_id=...")
    p.add_argument("--page-report", help="쪽마다 쓴 엔진과 이유를 이 파일에 한 줄씩 기록")
    a = p.parse_args()
    try:
        engine = create_engine(a.engine, **dict(o.split("=", 1) for o in a.engine_option))
    except (TypeError, ValueError) as e:
        p.error(f"엔진을 만들 수 없습니다: {e}")
    chunker = None if a.outline else Chunker(
        ChunkConfig(a.chunk_size, not a.no_ancestor_headings, a.merge_below)
    )
    report = open(a.page_report, "w", encoding="utf-8") if a.page_report else None
    for f in a.files:
        doc = parse(f, engine)
        for w in doc.warnings:
            print(f"{f}: {w}", file=sys.stderr)
        if report:
            for info in doc.pages:
                print(json.dumps({"source": f, **asdict(info)}, ensure_ascii=False), file=report, flush=True)
        if chunker is None:
            for b in doc.blocks:
                if b.kind in ("title", "heading"):
                    print("  " * (b.level or 0) + b.text)
        else:
            for c in chunker.chunk(doc):
                print(json.dumps(c.to_dict(), ensure_ascii=False))


if __name__ == "__main__":
    main()
