"""sample-docs 의 실제 문서로 변환 단계를 확인한다."""

import shutil
import unicodedata
from pathlib import Path

import pytest
import xlrd

from total_rag_indexer.convert import convert_file, engines, pipeline
from total_rag_indexer.convert.detect import detect
from total_rag_indexer.convert.inventory import Inventory

SAMPLES = Path(__file__).parent.parent / "sample-docs"
DATA = Path(__file__).parent / "data"
IWORK = {"pages", "numbers", "key"}
ENCRYPTED = "소비자물가동향_2025년12월.hwpx"


def nfc(text: str) -> str:
    """맥 파일 시스템은 한글 이름을 자모로 풀어서 돌려주므로, 비교 전에 합친다."""
    return unicodedata.normalize("NFC", text)


def samples(folder: str) -> list[Path]:
    """샘플은 저장소에 없다. python sample-docs/download.py 로 받지 않았으면 건너뛴다."""
    found = sorted((SAMPLES / folder).iterdir()) if (SAMPLES / folder).is_dir() else []
    return found or pytest.skip(f"샘플이 없습니다: {folder}")


def sample(folder: str, start: str) -> Path:
    path = next((p for p in samples(folder) if nfc(p.name).startswith(start)), None)
    return path or pytest.skip(f"샘플이 없습니다: {folder}/{start}")


def _has_soffice() -> bool:
    try:
        return bool(engines.find_soffice())
    except engines.EngineError:
        return False


needs_soffice = pytest.mark.skipif(not _has_soffice(), reason="LibreOffice 가 없습니다")


# ── 형식 알아내기 ──


@pytest.mark.parametrize("folder", ["doc", "ppt", "xls", "hwp", "docx", "pptx", "xlsx", "hwpx", "pdf", "html", *IWORK])
def test_detects_real_format(folder):
    files = samples(folder)
    for path in files:
        found = detect(path)
        assert found.kind == ("iwork" if folder in IWORK else folder), path.name
        assert found.encrypted == (nfc(path.name) == ENCRYPTED), path.name


def test_encrypted_document_is_reported(tmp_path):
    result = convert_file(sample("hwpx", ENCRYPTED), tmp_path)
    assert result.status == "failed"
    assert "암호화" in result.error


def test_wrong_extension_is_warned(tmp_path):
    renamed = tmp_path / "이름만.doc"
    shutil.copy(sample("hwp", "공공요금"), renamed)
    result = convert_file(renamed, tmp_path / "out")
    assert (result.status, result.source_format) == ("converted", "hwp")
    assert "실제 형식은 hwp" in result.warnings[0]


# ── LibreOffice 변환 ──


@needs_soffice
@pytest.mark.parametrize("folder", ["doc", "ppt"])
def test_office_keeps_headings_tables_images(folder, tmp_path):
    result = convert_file(sample(folder, "docling_legacy_sample."), tmp_path)
    assert result.status == "converted", result.error
    assert result.inventory.headings >= 2
    assert result.inventory.tables == 1
    assert result.inventory.images == (1 if folder == "doc" else 0)
    assert result.inventory.broken_images == 0


@needs_soffice
def test_xls_keeps_every_sheet(tmp_path):
    source = sample("xls", "도서관")
    result = convert_file(source, tmp_path)
    assert result.status == "converted", result.error
    assert result.inventory.units == xlrd.open_workbook(source).nsheets


@needs_soffice
def test_html_table_named_xls_becomes_xlsx(tmp_path):
    source = tmp_path / "매출.xls"
    source.write_text(
        '<html><meta charset="utf-8"><table><tr><td>지점</td><td>매출</td></tr><tr><td>서울</td><td>120</td></tr></table></html>',
        encoding="utf-8",
    )
    result = convert_file(source, tmp_path / "out")
    assert (result.status, result.output_format) == ("converted", "xlsx"), result.error
    assert result.inventory.text_chars == 9


# ── 한글 변환 ──


def test_hwp_keeps_tables_and_images(tmp_path):
    result = convert_file(sample("hwp", "민간_사전청약"), tmp_path)
    assert (result.status, result.engine) == ("converted", "hwp2hwpx"), result.error
    assert (result.inventory.tables, result.inventory.images) == (11, 5)
    assert result.warnings == []
    assert nfc(result.output) == result.output


def test_hwp_falls_back_when_primary_hangs(tmp_path):
    result = convert_file(DATA / "hwp2hwpx_hang.hwp", tmp_path, timeout=8)
    assert (result.status, result.engine) == ("converted", "rhwp"), result.error
    assert "보조 엔진" in result.warnings[0]


def test_warns_when_other_engine_found_more():
    chosen, other = Inventory(text_chars=100, tables=1), Inventory(text_chars=100, tables=3)
    assert pipeline._missing_compared_to(chosen, other) == ["rhwp 는 표 3개, 결과에는 1개입니다"]


# ── 실패 처리 ──


def test_corrupt_file_does_not_raise(tmp_path):
    broken = tmp_path / "깨짐.hwp"
    broken.write_bytes(sample("hwp", "공공요금").read_bytes()[:6000])
    result = convert_file(broken, tmp_path / "out", timeout=8)
    assert result.status in ("failed", "unsupported")
    assert result.output is None
    assert not list(tmp_path.glob("out/*"))


def _hwp_with_tracking_flag(tmp_path) -> Path:
    """머리 정보의 변경 추적 표시만 켠 hwp. 본문에는 지운 글이 없다."""
    import olefile

    copy = tmp_path / "추적.hwp"
    shutil.copyfile(sample("hwp", "공공요금"), copy)
    with olefile.OleFileIO(str(copy), write_mode=True) as ole:
        header = bytearray(ole.openstream("FileHeader").read())
        header[37] |= 0x40  # 32비트 속성의 bit 14
        ole.write_stream("FileHeader", bytes(header))
    return copy


def test_tracked_hwp_without_leftover_deletions_is_not_flagged(tmp_path):
    result = convert_file(_hwp_with_tracking_flag(tmp_path), tmp_path / "out")
    assert result.engine == "hwp2hwpx" and result.warnings == []


def test_leftover_deletions_are_warned(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "deletion_warning", lambda path: "지운 내용 1곳")
    assert "지운 내용 1곳" in convert_file(sample("hwp", "공공요금"), tmp_path / "out").warnings


def test_tracked_hwp_converted_by_fallback_engine_is_warned(tmp_path, monkeypatch):
    def fail(*args):
        raise engines.EngineError("시험용 실패")

    monkeypatch.setattr(engines, "hwp2hwpx", fail)
    result = convert_file(_hwp_with_tracking_flag(tmp_path), tmp_path / "out")
    assert result.engine == "rhwp" and any("변경 추적" in w for w in result.warnings)
