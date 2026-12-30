"""EmbeddingGemma. 이 프로세스 안에서 돌아가므로 글이 밖으로 나가지 않는다."""
from __future__ import annotations

from .common import as_document, as_query, normalize


class GemmaEmbedder:
    def __init__(self, model: str = "google/embeddinggemma-2", dimension: int = 768, path: str | None = None,
                 device: str | None = None, batch_size: int = 16):
        """path 는 이미지에 미리 넣어 둔 모델 폴더. 주지 않으면 처음 실행할 때 Hugging Face 에서 받는다."""
        import torch
        from sentence_transformers import SentenceTransformer

        self.model, self.dimension, self.batch_size = model, dimension, batch_size
        # float16 에서는 결과가 깨질 수 있다고 모델 문서가 알린다.
        dtype = torch.bfloat16 if (device or "").startswith("cuda") else torch.float32
        # 2 는 그림과 소리도 다루지만 글만 쓰므로 나머지는 읽지 않는다.
        config = {"vision_config": None, "audio_config": None} if "embeddinggemma-2" in model else {}
        self.st = SentenceTransformer(path or model, device=device, truncate_dim=dimension,
                                      model_kwargs={"dtype": dtype}, config_kwargs=config)
        self.destination = f"이 컴퓨터 안 ({model}, {self.st.device})"

    def _embed(self, texts: list[str]) -> list[list[float]]:
        # prompt="" 로 모델의 기본 머리말이 겹쳐 붙지 않게 한다.
        out = self.st.encode(texts, prompt="", batch_size=self.batch_size, normalize_embeddings=True, show_progress_bar=False)
        return [normalize([float(x) for x in v]) for v in out]

    def embed_documents(self, texts: list[str], title: str) -> list[list[float]]:
        return self._embed([as_document(t, title) for t in texts])

    def embed_query(self, text: str) -> list[float]:
        return self._embed([as_query(text)])[0]
