"""저장소 접속 시험. 멈추는 저장소가 있어 별도 프로세스로 돌리고 시간이 지나면 끝낸다.

비밀 값은 명령줄이나 환경 변수가 아니라 표준 입력으로 넘긴다.
"""
from __future__ import annotations

import json
import subprocess
import sys
from itertools import islice
from pathlib import PurePosixPath

from .config import SUPPORTED_EXT, Secret, SourceConfig

LOOK = 200


def probe(source: SourceConfig, timeout: int = 45) -> tuple[bool, str]:
    data = {"type": source.type, "options": source.options, "include": source.include, "exclude": source.exclude,
            "secret": [k for k, v in source.options.items() if isinstance(v, Secret)]}
    try:
        p = subprocess.run([sys.executable, "-m", "doc_indexer.probe"], input=json.dumps(data), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"{timeout}초 안에 응답이 없습니다. 주소와 방화벽을 확인하세요"
    try:
        r = json.loads(p.stdout.splitlines()[-1])
    except (IndexError, ValueError):
        return False, f"시험 프로세스가 비정상으로 끝났습니다 (코드 {p.returncode})"
    return r["ok"], r["detail"]


def _main() -> None:
    from .pipeline import _selected

    d = json.load(sys.stdin)
    try:
        options = {k: Secret(v) if k in d["secret"] else v for k, v in d["options"].items()}
        sc = SourceConfig("probe", d["type"], d["include"], d["exclude"], options)
        seen = list(islice(sc.build().list(), LOOK))
        picked = [o for o in seen if _selected(sc, o)]
        good = [o for o in picked if PurePosixPath(o.name).suffix.lower() in SUPPORTED_EXT]
        if not seen:
            detail = "접속했지만 파일이 없습니다. 경로를 확인하세요"
        else:
            more = "개 이상" if len(seen) == LOOK else "개"
            detail = f"접속했습니다. 파일 {len(seen)}{more} 중 처리할 문서 {len(good)}개"
            if good:
                detail += f" (예: {', '.join(o.name for o in good[:3])})"
        r = {"ok": bool(seen), "detail": detail}
    except Exception as e:
        r = {"ok": False, "detail": f"{type(e).__name__}: {e}"[:600]}
    print("\n" + json.dumps(r))


if __name__ == "__main__":
    _main()
