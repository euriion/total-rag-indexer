"""구형 오피스 문서(doc, ppt, xls, hwp)를 신형(docx, pptx, xlsx, hwpx)으로 바꾸는 단계."""

from .pipeline import ConversionResult, convert_file

__all__ = ["ConversionResult", "convert_file"]
