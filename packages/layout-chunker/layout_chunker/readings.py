"""한자 옆에 한글 음을 붙인다: 江陵 -> 江陵(강릉). 한글로 검색해도 한자로 쓴 글이 나오게 한다.

독음 자료는 libhangul 의 한자 사전에서 뽑았다 (data/NOTICE.txt).
"""
from __future__ import annotations

import gzip
import re
import unicodedata
from collections.abc import Iterable
from functools import lru_cache
from importlib import resources

_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_KANA = re.compile(r"[\u3041-\u30ff]")
_HANGUL = re.compile(r"[가-힣]")
_LONGEST = 6
# 이 글자 뒤에서는 새 낱말이 시작하므로 두음법칙을 적용한다: 江東面 + 龍... , 番地 + 李...
_AREA = set("道市郡邑面里洞區")
_ENDS = ("番地", "知事", "長官", "委員", "所長", "部長", "會長", "社長", "局長", "課長", "署長", "代理", "大統領")
_SURNAMES = {"金": "김", "李": "이", "沈": "심"}
_AFTER_VOWEL = {"律": "율률", "率": "율률", "栗": "율률", "列": "열렬", "烈": "열렬", "裂": "열렬"}
# 사전에 없는 간체와 일본식 약자는 같은 글자의 정자로 찾는다.
_SAME = str.maketrans("镜馆县庄会国学区号边关东门车长马龙", "鏡館縣莊會國學區號邊關東門車長馬龍")


@lru_cache(maxsize=1)
def _table() -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    raw = gzip.decompress(resources.files(__package__).joinpath("data/hanja.txt.gz").read_bytes()).decode()
    chars, words = raw.split("\n\n")
    return (
        {ln[0]: (ln[1], ln[2]) for ln in chars.splitlines()},  # 글자 -> (낱말 안에서의 음, 낱말 첫머리의 음)
        {ln[: len(ln) // 2]: ln[len(ln) // 2 :] for ln in words.splitlines()},
    )


def reading(run: str, after_digit: bool = False) -> str:
    """한자만으로 된 글의 한글 음. 모르는 글자는 그대로 둔다. 숫자 뒤의 年, 里 는 낱말 첫머리가 아니다: 1963年(년)"""
    chars, words = _table()
    s = unicodedata.normalize("NFKC", run).translate(_SAME)
    out, i, fresh = "", 0, not after_digit
    while i < len(s):
        n = next((n for n in range(min(_LONGEST, len(s) - i), 1, -1) if s[i : i + n] in words), 0)
        if n:
            out += words[s[i : i + n]]
            middle, first = chars.get(s[i], ("", ""))
            if i == 0 and after_digit and middle and out[0] == first:
                out = middle + out[1:]  # 1997年度(년도)
        else:
            n = 1
            middle, first = chars.get(s[i], (s[i], s[i]))
            # 뒤에 이름 두 자가 더 있는 李, 金, 沈 은 성으로 본다.
            surname = _SURNAMES.get(s[i]) if i and fresh and len(s) - i >= 3 else None
            if s[i] in _AFTER_VOWEL and not fresh:  # 모음이나 ㄴ 뒤에서는 율, 열: 比率(비율), 能率(능률)
                middle = _AFTER_VOWEL[s[i]][(ord(out[-1]) - 0xAC00) % 28 not in (0, 4)] if out else first
            out += surname or (first if fresh else middle)
        i += n
        fresh = s[i - 1] in _AREA or s[:i].endswith(_ENDS)
    return out


def annotate(text: str) -> str:
    def add(m: re.Match[str]) -> str:
        run, before, after = m.group(), text[: m.start()], text[m.end() :]
        said = reading(run, bool(re.search(r"\d$", before)))
        if said == run:
            return run
        # "개정(改正)", "改正(개정)" 처럼 이미 음을 적은 것은 그대로 둔다.
        if after.startswith(f"({said}") or after.startswith(f"（{said}"):
            return run
        if re.search(r"[(（]\s*$", before) and re.sub(r"\s", "", before.rstrip(" (（"))[-len(said) :] == said:
            return run
        return f"{run}({said})"

    return _RUN.sub(add, text)


def is_korean_text(texts: Iterable[str]) -> bool:
    """한자가 있어도 중국어나 일본어 문서에는 한국 한자음을 붙이지 않는다."""
    hanja = hangul = kana = 0
    for t in texts:
        hanja += sum(map(len, _RUN.findall(t)))
        hangul += len(_HANGUL.findall(t))
        kana += len(_KANA.findall(t))
    return hanja > 0 and hangul * 10 >= hanja and kana * 2 < hangul
