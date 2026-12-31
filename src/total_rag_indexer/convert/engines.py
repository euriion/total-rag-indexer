"""변환 엔진. 모두 별도 프로세스로 실행해서, 멈추거나 죽어도 본체가 영향받지 않게 한다."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path

import jdk4py

VENDOR = Path(__file__).parent / "vendor"
HWP2HWPX_JAR = VENDOR / "hwp2hwpx-cli.jar"


class EngineError(RuntimeError):
    """변환 엔진이 실패했거나 제한 시간을 넘겼다."""


def _run(command: list[str], timeout: float, env: dict[str, str] | None = None) -> str:
    """제한 시간이 지나면 자식 프로세스까지 한꺼번에 끝낸다. 표준 오류와 출력을 합쳐 돌려준다."""
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )
    try:
        raw, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise EngineError(f"제한 시간 {timeout:g}초를 넘겼습니다") from None
    output = raw.decode("utf-8", "replace").strip()
    if process.returncode != 0:
        lines = output.splitlines() or [f"종료 코드 {process.returncode}"]
        raise EngineError(next((x for x in lines if "Exception" in x or "Error" in x), lines[-1])[:300])
    return output


# ── LibreOffice: doc, ppt, xls ──

_FILTERS = {
    "docx": "docx:MS Word 2007 XML",
    "pptx": "pptx:Impress MS PowerPoint 2007 XML",
    "xlsx": "xlsx:Calc MS Excel 2007 XML",
}

# 업로드된 문서가 매크로를 실행하거나 외부 주소를 불러오지 못하게 막는 설정
_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop></item>
</oor:items>
"""


def find_soffice() -> str:
    candidates = [
        os.environ.get("SOFFICE_PATH"),
        shutil.which("soffice"),
        shutil.which("libreoffice"),
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    raise EngineError("LibreOffice 를 찾지 못했습니다. 설치하거나 SOFFICE_PATH 를 지정하세요")


def libreoffice(source: Path, target: Path, timeout: float, source_kind: str) -> list[str]:
    """실행마다 전용 프로필을 써서 여러 변환을 동시에 돌려도 서로 막지 않게 한다."""
    kind = target.suffix.lstrip(".")
    with tempfile.TemporaryDirectory(prefix="total-rag-indexer-lo-") as tmp:
        work = Path(tmp)
        profile = work / "profile"
        (profile / "user").mkdir(parents=True)
        (profile / "user" / "registrymodifications.xcu").write_text(_PROFILE, encoding="utf-8")
        # 확장자가 실제 형식과 다르면 LibreOffice 가 잘못 여는 일이 있어 맞는 확장자로 복사한다
        staged = work / f"input.{source_kind}"
        shutil.copyfile(source, staged)
        out = work / "out"
        command = [find_soffice(), "--headless", "--norestore", "--nolockcheck",
                   f"-env:UserInstallation={profile.as_uri()}"]
        if source_kind == "html":
            command.append("--infilter=HTML (StarCalc)")
        command += ["--convert-to", _FILTERS[kind], "--outdir", str(out), str(staged)]
        log = _run(command, timeout)
        produced = out / f"input.{kind}"
        # LibreOffice 는 실패해도 종료 코드 0 을 돌려줄 때가 있어 결과 파일을 직접 확인한다
        if not produced.exists():
            raise EngineError(f"LibreOffice 가 결과를 만들지 못했습니다: {log[-200:]}")
        shutil.move(produced, target)
    return []


@lru_cache(maxsize=1)
def libreoffice_version() -> str:
    output = _run([find_soffice(), "--version"], 60)
    match = re.search(r"LibreOffice(?:Dev)? ([\d.]+)", output)
    return match.group(1) if match else output[:40]


# ── hwp2hwpx (Java): hwp 기본 엔진 ──


def hwp2hwpx(source: Path, target: Path, timeout: float) -> list[str]:
    command = [str(jdk4py.JAVA), "-Xmx1g", "-Djava.awt.headless=true",
               "-jar", str(HWP2HWPX_JAR), str(source), str(target)]
    _run(command, timeout)
    return []


def hwp2hwpx_version() -> str:
    return (VENDOR / "VERSION").read_text(encoding="utf-8").strip()


# ── rhwp (Rust): hwp 보조 엔진 ──

_RHWP_CODE = "import sys, rhwp; rhwp.parse(sys.argv[1]).export_hwpx(sys.argv[2])"


def rhwp(source: Path, target: Path, timeout: float) -> list[str]:
    """rhwp 는 그림 등을 빠뜨려도 성공으로 끝나고 출력에만 남기므로, 그 내용을 경고로 돌려준다."""
    log = _run([sys.executable, "-I", "-c", _RHWP_CODE, str(source), str(target)], timeout)
    return [f"rhwp: {line}" for line in log.splitlines() if "실패" in line or "누락" in line]


def rhwp_version() -> str:
    return version("rhwp-python")
