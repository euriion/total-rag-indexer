from __future__ import annotations

import math


def normalize(v: list[float]) -> list[float]:
    """차원을 줄인 벡터는 길이가 1이 아닐 수 있어 늘 맞춘다. 저장소마다 거리 계산이 같아진다."""
    n = math.sqrt(sum(x * x for x in v))
    if not n or math.isnan(n):
        raise RuntimeError("임베딩 결과가 0 이거나 숫자가 아닙니다")
    return [x / n for x in v]


# Gemini Embedding 2 와 EmbeddingGemma 가 함께 쓰는 검색용 머리말
def as_document(text: str, title: str) -> str:
    return f"title: {title or 'none'} | text: {text}"


def as_query(text: str) -> str:
    return f"task: search result | query: {text}"
