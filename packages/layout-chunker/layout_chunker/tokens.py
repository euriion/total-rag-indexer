"""토큰 수 세기. Agent Search 는 토크나이저를 공개하지 않아 Gemini 계열 토크나이저를 기본으로 쓴다."""
from __future__ import annotations

import hashlib
import os
import urllib.request
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

TokenCounter = Callable[[str], int]

_URL = (
    "https://raw.githubusercontent.com/google/gemma_pytorch/"
    "014acb7ac4563a5f77c76d7ff98f31b568c16508/tokenizer/gemma3_cleaned_262144_v2.spiece.model"
)
_SHA256 = "1299c11d7cf632ef3b4e11937501358ada021bbdf7c47638d13c0ee982f2e79c"


def _model_path() -> Path:
    if p := os.environ.get("LAYOUT_CHUNKER_TOKENIZER"):
        return Path(p)
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "layout_chunker" / "gemma3.spiece.model"


def download_tokenizer() -> Path:
    """토크나이저를 받아 둔다. 컨테이너 이미지를 만들 때 한 번 실행하면 된다."""
    path = _model_path()
    if not path.exists():
        data = urllib.request.urlopen(_URL, timeout=60).read()
        if hashlib.sha256(data).hexdigest() != _SHA256:
            raise RuntimeError("토크나이저 파일의 해시가 맞지 않습니다")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    return path


@lru_cache(maxsize=1)
def gemma_counter() -> TokenCounter:
    import sentencepiece

    sp = sentencepiece.SentencePieceProcessor(model_file=str(download_tokenizer()))
    return lambda text: len(sp.encode(text))
