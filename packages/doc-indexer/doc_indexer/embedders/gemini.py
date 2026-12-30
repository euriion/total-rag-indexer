"""Gemini 임베딩 모델. 글이 Google 서버로 전송된다.

location 에는 기본값이 없다. 서울에서 처리된다는 보장이 없으므로 어디로 보낼지 직접 정해야 한다.
"""
from __future__ import annotations

from typing import Any

from google import genai
from google.genai import types

from .common import as_document, as_query, normalize


class GeminiEmbedder:
    def __init__(self, project: str, location: str, model: str = "gemini-embedding-2", dimension: int = 768,
                 batch_size: int = 32, base_url: str | None = None, credentials: Any = None):
        self.model, self.dimension, self.batch_size = model, dimension, batch_size
        self.destination = f"Google Cloud {location} ({model}, 프로젝트 {project})"
        self._v1 = model.startswith("gemini-embedding-001")
        self.client = genai.Client(
            vertexai=True, project=project, location=location, credentials=credentials,
            http_options=types.HttpOptions(
                base_url=base_url, timeout=60_000,
                retry_options=types.HttpRetryOptions(attempts=6, initial_delay=1, max_delay=60)))

    def _embed(self, texts: list[str], task: str, title: str | None = None) -> list[list[float]]:
        # 001 만 task_type 을 지원한다. 2 는 글 앞의 머리말로 용도를 알린다.
        extra = {"task_type": task, "title": title} if self._v1 else {}
        config = types.EmbedContentConfig(output_dimensionality=self.dimension, **extra)
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch_size):
            batch = texts[i:i + self.batch_size]
            # 글마다 Content 로 감싸지 않으면 전부 합친 벡터 하나가 돌아온다.
            contents = [types.Content(role="user", parts=[types.Part.from_text(text=t)]) for t in batch]
            r = self.client.models.embed_content(model=self.model, contents=contents, config=config)
            if len(r.embeddings or []) != len(batch):
                raise RuntimeError(f"글 {len(batch)}개를 보냈는데 벡터 {len(r.embeddings or [])}개가 돌아왔습니다")
            out += [normalize(e.values) for e in r.embeddings]
        return out

    def embed_documents(self, texts: list[str], title: str) -> list[list[float]]:
        if self._v1:
            return self._embed(texts, "RETRIEVAL_DOCUMENT", title)
        return self._embed([as_document(t, title) for t in texts], "")

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text], "RETRIEVAL_QUERY")[0] if self._v1 else self._embed([as_query(text)], "")[0]
