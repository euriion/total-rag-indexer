"""파일 하나를 받아 형식을 알아내고, 맞는 엔진으로 변환하고, 결과를 검사한다."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

from lxml import etree

from . import engines
from .detect import detect
from .hwp_deletions import deletion_warning
from .inventory import Inventory, take_inventory

TARGETS = {"doc": "docx", "ppt": "pptx", "xls": "xlsx", "hwp": "hwpx", "hwp3": "hwpx"}
MODERN = {"docx", "pptx", "xlsx", "hwpx"}
_EXTENSION_OF = {"hwp3": "hwp"}


@dataclass
class ConversionResult:
    source: str
    source_sha256: str
    source_format: str
    status: str  # converted, passthrough, unsupported, failed
    output: str | None = None  # 다음 단계가 읽을 파일. passthrough 면 원본 경로
    output_format: str | None = None
    engine: str | None = None
    engine_version: str | None = None
    inventory: Inventory | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    seconds: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def convert_file(source: Path | str, out_dir: Path | str, timeout: float = 120.0) -> ConversionResult:
    """변환 실패도 예외가 아니라 status 로 알린다. 문서 수천 개를 돌릴 때 하나 때문에 멈추지 않기 위해서다."""
    source, out_dir = Path(source), Path(out_dir)
    started = time.monotonic()
    digest = _sha256(source)
    found = detect(source)
    result = ConversionResult(str(source), digest, found.kind, "failed")

    extension = source.suffix.lower().lstrip(".")
    if extension != _EXTENSION_OF.get(found.kind, found.kind):
        result.warnings.append(f"확장자는 .{extension} 이지만 실제 형식은 {found.kind} 입니다")

    if found.kind == "hwp" and not found.encrypted and (leak := deletion_warning(source)):
        # 변환 엔진이 삭제 표시를 옮기지 않아, 지운 글이 본문에 남은 문서는 그 글이 되살아난다
        result.warnings.append(leak)

    # 사내 시스템이 엑셀이라며 내려주는 HTML 표는 엑셀로 바꿔 준다
    target_kind = "xlsx" if found.kind == "html" and extension in ("xls", "xlsx") else TARGETS.get(found.kind)

    try:
        if found.encrypted:
            result.error = "암호화된 문서입니다 (암호 설정 또는 배포용 저장)"
        elif found.kind in MODERN:
            result.status, result.output, result.output_format = "passthrough", str(source), found.kind
            result.inventory = take_inventory(source, found.kind)
        elif target_kind is None:
            result.status = "unsupported"
            result.error = f"이 단계에서 변환하지 않는 형식입니다: {found.kind}"
        else:
            out_dir.mkdir(parents=True, exist_ok=True)
            # 이름이 같은 다른 문서끼리 덮어쓰지 않도록 내용 지문을 붙인다
            # 맥은 한글 파일 이름을 자모로 풀어 돌려준다. 리눅스에서도 같은 이름이 되도록 합친다
            stem = unicodedata.normalize("NFC", source.stem)
            target = out_dir / f"{stem}.{digest[:8]}.{target_kind}"
            with tempfile.TemporaryDirectory(prefix="total-rag-indexer-") as tmp:
                if target_kind == "hwpx":
                    produced = _convert_hwp(source, Path(tmp), found.kind, timeout, result)
                else:
                    produced = _convert_office(source, Path(tmp), found.kind, target_kind, timeout, result)
                _publish(produced, target)
            result.status, result.output, result.output_format = "converted", str(target), target_kind
            _check_inventory(result)
    except (engines.EngineError, etree.XMLSyntaxError, OSError, ValueError, KeyError, IndexError) as error:
        # 결과 파일이 깨진 경우(XML 오류, 필수 부품 없음)도 변환 실패로 본다
        result.status = "failed"
        result.error = f"{type(error).__name__}: {error}"
    result.seconds = round(time.monotonic() - started, 2)
    return result


def _publish(produced: Path, target: Path) -> None:
    """다 만든 뒤 한 번에 이름을 바꿔, 쓰다 만 파일을 다음 단계가 읽지 않게 한다."""
    partial = target.with_name(target.name + ".partial")
    shutil.copyfile(produced, partial)
    os.replace(partial, target)


def _convert_office(
    source: Path, tmp: Path, kind: str, target_kind: str, timeout: float, result: ConversionResult
) -> Path:
    out = tmp / f"out.{target_kind}"
    result.warnings += engines.libreoffice(source, out, timeout, kind)
    result.engine, result.engine_version = "libreoffice", engines.libreoffice_version()
    result.inventory = take_inventory(out, target_kind)
    return out


def _convert_hwp(source: Path, tmp: Path, kind: str, timeout: float, result: ConversionResult) -> Path:
    """hwp2hwpx 를 기본으로 쓰고, 실패하면 rhwp 로 바꾼다.

    한글이 직접 저장한 hwpx 와 비교했을 때 hwp2hwpx 는 변환에 성공하면 내용이 거의 그대로였지만
    일부 파일에서 멈췄고, rhwp 는 더 많은 파일을 열지만 가끔 표나 그림을 조용히 빠뜨렸다.
    그래서 둘 다 돌려 서로 확인한다.
    """
    java, java_error = None, "HWP 3.0 은 hwp2hwpx 가 지원하지 않습니다"
    if kind == "hwp":
        java, java_error, _ = _attempt(engines.hwp2hwpx, source, tmp / "java.hwpx", min(timeout, 60.0))
    rust, rust_error, rust_warnings = _attempt(engines.rhwp, source, tmp / "rust.hwpx", timeout)

    if java is not None:
        result.engine, result.engine_version = "hwp2hwpx", engines.hwp2hwpx_version()
        result.inventory = java
        if rust is not None:
            result.warnings += _missing_compared_to(java, rust)
        return tmp / "java.hwpx"
    if rust is not None:
        result.engine, result.engine_version = "rhwp", engines.rhwp_version()
        result.inventory = rust
        result.warnings.append(f"보조 엔진으로 변환해 표나 그림이 빠졌을 수 있습니다 (기본 엔진: {java_error})")
        result.warnings += rust_warnings
        if detect(source).tracked_changes:
            # 지운 글이 새지 않는다고 실제 문서로 확인한 것은 hwp2hwpx 뿐이다
            result.warnings.append("변경 추적이 있는 hwp 를 보조 엔진으로 변환했습니다. 지운 글이 결과에 남았는지 확인하세요")
        return tmp / "rust.hwpx"
    raise engines.EngineError(f"hwp2hwpx: {java_error} / rhwp: {rust_error}")


def _attempt(engine, source: Path, out: Path, timeout: float):
    """(집계, 오류, 경고) 를 돌려준다. 파일이 나왔어도 열리지 않으면 실패다."""
    try:
        warnings = engine(source, out, timeout)
        return take_inventory(out, "hwpx"), None, warnings
    except Exception as error:  # 깨진 결과물은 여러 종류의 예외를 낸다. 다른 엔진으로 넘어가면 된다
        return None, f"{type(error).__name__}: {error}"[:300], []


def _missing_compared_to(chosen: Inventory, other: Inventory) -> list[str]:
    """다른 엔진이 더 많이 찾아낸 항목이 있으면 사람이 확인하도록 알린다."""
    labels = {"tables": "표", "images": "그림", "headings": "제목"}
    found = [
        f"rhwp 는 {label} {getattr(other, name)}개, 결과에는 {getattr(chosen, name)}개입니다"
        for name, label in labels.items()
        if getattr(other, name) > getattr(chosen, name)
    ]
    if other.text_chars > chosen.text_chars * 1.02 + 10:
        found.append(f"rhwp 는 글자 {other.text_chars}개, 결과에는 {chosen.text_chars}개입니다")
    return found


def _check_inventory(result: ConversionResult) -> None:
    inv = result.inventory
    if inv.broken_images:
        result.warnings.append(f"그림 {inv.broken_images}개의 파일이 빠졌습니다")
    if inv.text_chars == 0:
        result.warnings.append("글자가 없습니다. 그림만 있는 문서라면 OCR 이 필요합니다")


def _sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()
