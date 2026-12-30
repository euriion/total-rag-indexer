"""화면의 주기 선택과 cron 식을 서로 바꾼다. 화면에 없는 모양은 cron 그대로 보여 준다."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from ..managed import InputError

DAYS = {"1": "월", "2": "화", "3": "수", "4": "목", "5": "금", "6": "토", "0": "일"}


def build(form: Mapping[str, Any], days: list[str]) -> str:
    mode = form.get("mode")
    if mode == "cron":
        return " ".join(str(form.get("cron") or "").split())
    if mode == "minutes":
        n = str(form.get("every") or "")
        if n not in ("5", "10", "15", "30"):
            raise InputError("every", "간격을 고르세요")
        return f"*/{n} * * * *"
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", str(form.get("time") or ""))
    if mode == "hourly":
        minute = str(form.get("minute") or "0")
        if not minute.isascii() or not minute.isdigit() or int(minute) > 59:
            raise InputError("minute", "분은 0에서 59 사이입니다")
        return f"{int(minute)} * * * *"
    if not m:
        raise InputError("time", "시각을 고르세요")
    at = f"{int(m[2])} {int(m[1])}"
    if mode == "daily":
        return f"{at} * * *"
    if mode == "weekly":
        picked = [d for d in DAYS if d in days]
        if not picked:
            raise InputError("days", "요일을 하나 이상 고르세요")
        return f"{at} * * {','.join(picked)}"
    if mode == "monthly":
        day = str(form.get("day") or "")
        if day not in [str(d) for d in range(1, 29)] + ["L"]:
            raise InputError("day", "날짜를 고르세요")
        return f"{at} {day} * *"
    raise InputError("mode", "주기를 고르세요")


def parse(cron: str) -> dict[str, Any]:
    out: dict[str, Any] = {"mode": "cron", "cron": cron, "time": "02:00", "minute": "0", "every": "30", "days": ["1"], "day": "1"}
    if m := re.fullmatch(r"\*/(5|10|15|30) \* \* \* \*", cron):
        return out | {"mode": "minutes", "every": m[1]}
    if m := re.fullmatch(r"(\d+) \* \* \* \*", cron):
        return out | {"mode": "hourly", "minute": m[1]}
    if m := re.fullmatch(r"(\d+) (\d+) (\*|\d+|L) \* (\*|[0-6](?:,[0-6])*)", cron):
        out["time"] = f"{int(m[2]):02d}:{int(m[1]):02d}"
        if m[3] == "*" and m[4] == "*":
            return out | {"mode": "daily"}
        if m[3] == "*":
            return out | {"mode": "weekly", "days": m[4].split(",")}
        if m[4] == "*" and (m[3] == "L" or 1 <= int(m[3]) <= 28):
            return out | {"mode": "monthly", "day": m[3]}
    return out


def describe(cron: str) -> str:
    p = parse(cron)
    return {
        "minutes": lambda: f"{p['every']}분마다",
        "hourly": lambda: f"매시 {p['minute']}분",
        "daily": lambda: f"매일 {p['time']}",
        "weekly": lambda: f"매주 {'·'.join(DAYS[d] for d in p['days'])} {p['time']}",
        "monthly": lambda: f"매월 {'마지막 날' if p['day'] == 'L' else p['day'] + '일'} {p['time']}",
        "cron": lambda: f"cron {cron}",
    }[p["mode"]]()
