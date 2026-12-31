"""한글과 한자가 섞인 글을 두 인식 모델로 읽어 합친다.

한국어 모델은 한자를 모르고 한자 모델은 한글을 모른다. 서로 모르는 글자는 비워 두거나 낮은 신뢰도로 읽으므로,
한 줄을 두 모델로 읽은 뒤 글자마다 위치와 신뢰도를 견줘 고른다. 한자가 확실히 있는 줄만 바꾸고 나머지 줄은 그대로 둔다.
"""
from __future__ import annotations

import warnings
from typing import Any, Callable, NamedTuple

import numpy as np

SURE = 0.9  # 이만큼 확실한 한자가 두 자 이상이어야 한자가 있는 줄로 본다
MIN_GAP = 2.5  # 서로 다른 모델이 읽은 두 글자가 이보다 가까우면 같은 자리로 본다 (글자 하나의 폭은 4 안팎)
# 한자 모델이 한글 토씨를 자주 잘못 읽는 글자 (에, 는, 를, 과, 고, 로, 하, 이, 히). 진짜 한자일 수도 있어 확신만 낮춘다.
LOOKALIKE = set("叫亡号导耳斗卫呈司刘引对")
STRIDE, HEIGHT = 8, 48  # 인식 모델은 높이 48 로 맞춘 줄을 8 화소마다 한 번씩 읽는다


class Char(NamedTuple):
    text: str
    pos: float
    prob: float


def is_hanja(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf" or "\uf900" <= ch <= "\ufaff"


def is_hangul(ch: str) -> bool:
    return "가" <= ch <= "힣"


def decode(probs: np.ndarray, letters: list[str]) -> list[Char]:
    """인식 모델의 출력(위치 x 글자)을 글자와 그 위치로 바꾼다."""
    best, conf = probs.argmax(-1), probs.max(-1)
    out: list[Char] = []
    start = 0
    for i in range(1, len(best) + 1):
        if i == len(best) or best[i] != best[start]:
            if best[start]:
                out.append(Char(letters[best[start]], (start + i - 1) / 2, float(conf[start:i].max())))
            start = i
    return out


def has_hanja(chars: list[Char], korean: list[Char]) -> bool:
    """한국어 모델이 비워 둔 자리에 확실한 한자가 두 자 이상 있는가.

    한자 모델은 흐린 한글도 높은 신뢰도로 한자라고 읽을 때가 있다. 그런 자리는 한국어 모델도 읽었으므로 세지 않는다.
    """
    taken = [c.pos for c in korean if c.prob >= 0.5 and c.text != " "]
    return sum(is_hanja(c.text) and c.prob >= SURE and all(abs(c.pos - p) >= MIN_GAP for p in taken) for c in chars) >= 2


def merge(korean: list[Char], hanja: list[Char]) -> list[Char]:
    """겹치지 않게 고른 글자들의 신뢰도 합이 가장 큰 조합을 찾는다."""
    hanja = [c._replace(prob=c.prob * 0.7) if c.text in LOOKALIKE else c for c in hanja]
    items = sorted([(c, 0) for c in korean if c.text != " "] + [(c, 1) for c in hanja if c.text != " " and not is_hangul(c.text)],
                   key=lambda x: x[0].pos)
    total: list[float] = []
    before: list[int] = []
    for i, (c, src) in enumerate(items):
        value, prev = c.prob - 0.25, -1  # 0.25: 신뢰도가 낮은 글자는 넣지 않는 편이 낫다
        for j in range(i):
            other, other_src = items[j]
            if (src == other_src or c.pos - other.pos >= MIN_GAP) and total[j] + c.prob - 0.25 > value:
                value, prev = total[j] + c.prob - 0.25, j
        total.append(value)
        before.append(prev)
    out = []
    i = max(range(len(items)), key=total.__getitem__, default=-1)
    while i >= 0:
        out.append(items[i][0])
        i = before[i]
    return _with_spaces(out[::-1], korean)


def _with_spaces(chars: list[Char], korean: list[Char]) -> list[Char]:
    """한국어 모델이 두 한글 사이에서 읽은 띄어쓰기를 되살린다."""
    spaces = [c for c in korean if c.text == " "]
    out: list[Char] = []
    for c in chars:
        if out and any(out[-1].pos < s.pos < c.pos for s in spaces) and not (is_hanja(out[-1].text) and is_hanja(c.text)):
            out.append(Char(" ", (out[-1].pos + c.pos) / 2, 1.0))
        out.append(c)
    return out


def unsure_spans(chars: list[Char], width: float) -> list[tuple[float, float]]:
    """확실한 한자 사이에 낀 구간의 (왼쪽, 오른쪽). 글자가 빠졌거나 확실하지 않은 구간만 고른다."""
    sure = [i for i, c in enumerate(chars) if is_hanja(c.text) and c.prob >= SURE]
    if len(sure) < 2:
        return []
    gaps = np.diff([chars[i].pos for i in sure])
    size = float(np.median(gaps[gaps < 8])) if (gaps < 8).any() else 4.5
    out = []
    for a, b in zip([-1, *sure], [*sure, len(chars)]):
        left = chars[a].pos + size / 2 if a >= 0 else 0.0
        right = chars[b].pos - size / 2 if b < len(chars) else width
        inside = [c for c in chars[a + 1 : b] if c.text != " "]
        if right - left >= size * 0.6 and (any(c.prob < SURE for c in inside) or right - left >= size * (len(inside) + 0.7)):
            out.append((left, right))
    return out


class _Reader:
    """인식 모델을 부르면서 글자마다의 위치와 신뢰도까지 얻는다."""

    def __init__(self, model: Any):
        self.model = model
        predictor = getattr(model, "_predictor", model)
        self.decoder = predictor.post_op
        self.lines: list[list[Char]] = []
        predictor.post_op = self._post

    def _post(self, preds, **kwargs):
        self.lines += [decode(p, self.decoder.character) for p in np.asarray(preds[0])]
        return self.decoder(preds, **kwargs)

    def __call__(self, images: list) -> tuple[list[dict], list[list[Char]]]:
        self.lines = []
        results = list(self.model(images))
        return results, self.lines


class HanjaRecognizer:
    """한국어 인식 모델 자리에 넣는다. 한자가 있을 법한 줄만 한자 모델로 한 번 더 읽는다."""

    def __init__(self, korean: Any, load_hanja: Callable[[], Any]):
        self.enabled = True
        self.korean_model = korean
        self.korean = _Reader(korean)
        self._load_hanja, self._hanja = load_hanja, None

    def hanja(self, images: list) -> list[list[Char]]:
        if self._hanja is None:  # 필요한 줄이 처음 나왔을 때 불러온다
            try:
                self._hanja = _Reader(self._load_hanja())
            except Exception as e:  # 모델을 내려받지 못해도 문서 전체를 잃지 않는다
                self.enabled = False
                warnings.warn(f"한자 모델을 불러오지 못해 한국어 모델만 씁니다: {e}", stacklevel=2)
                return [[] for _ in images]
        return self._hanja(images)[1]

    def __getattr__(self, name: str) -> Any:
        return getattr(self.korean_model, name)

    def __call__(self, images: list, **kwargs: Any):
        if kwargs.get("return_word_box") or not self.enabled:
            yield from self.korean_model(images, **kwargs)
            return
        images = [images] if isinstance(images, np.ndarray) else list(images)
        results, korean = self.korean(images)
        if len(korean) != len(images):
            yield from results
            return
        todo = [i for i, im in enumerate(images) if _doubtful(korean[i], im)]
        read = dict(zip(todo, self.hanja([images[i] for i in todo]))) if todo else {}
        if any(has_hanja(h, korean[i]) for i, h in read.items()) and (rest := [i for i in range(len(images)) if i not in read]):
            # 한자가 있는 쪽이면 '1963年4月' 처럼 한국어 모델이 한자를 조용히 건너뛴 줄도 있다.
            read.update(zip(rest, self.hanja([images[i] for i in rest])))
        read = {i: h for i, h in read.items() if has_hanja(h, korean[i])}
        self._reread(images, korean, read)
        merged = {i: merge(korean[i], h) for i, h in read.items()}
        for i, res in enumerate(results):
            if chars := merged.get(i):
                res["rec_text"] = "".join(c.text for c in chars)
                res["rec_score"] = float(np.mean([c.prob for c in chars]))
            yield res

    def _reread(self, images: list, korean: list[list[Char]], hanja: dict[int, list[Char]]) -> None:
        """한자 사이의 한글은 한자 때문에 놓치기 쉬워 그 부분만 잘라 한국어 모델로 다시 읽는다. korean 을 직접 고친다."""
        jobs = []
        for i, h in hanja.items():
            im = images[i]
            px = STRIDE * im.shape[0] / HEIGHT
            for left, right in unsure_spans(merge(korean[i], h), im.shape[1] / px):
                start = max(int((left - 0.3) * px), 0)
                crop = im[:, start : int((right + 0.7) * px) + 1]
                if crop.shape[1] >= 4:
                    jobs.append((i, left, right, start / px, crop))
        if not jobs:
            return
        _, lines = self.korean([j[-1] for j in jobs])
        for (i, left, right, start, _), new in zip(jobs, lines):
            old = [c for c in korean[i] if left - 0.5 <= c.pos <= right + 0.5]
            new = [c._replace(pos=c.pos + start) for c in new if left - 0.5 <= c.pos + start <= right + 0.5]
            if any(is_hangul(c.text) for c in new) and sum(c.prob - 0.5 for c in new) > sum(c.prob - 0.5 for c in old):
                korean[i] = sorted([c for c in korean[i] if c not in old] + new, key=lambda c: c.pos)


def _doubtful(chars: list[Char], image: np.ndarray) -> bool:
    """한국어 모델이 자신 없어 하거나 글자 사이를 넓게 비워 둔 줄"""
    letters = [c for c in chars if c.text != " "]
    if not letters or min(c.prob for c in letters) < 0.8:
        return True
    edges = [0.0, *(c.pos for c in letters), image.shape[1] * HEIGHT / image.shape[0] / STRIDE]
    return max(b - a for a, b in zip(edges, edges[1:])) > 9
