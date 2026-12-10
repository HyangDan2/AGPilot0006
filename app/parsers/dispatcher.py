from typing import Dict, Type
from app.parsers.base import BaseParser
from app.parsers.pdf_parser import PDFParser
from app.parsers.docx_parser import DOCXParser
from app.parsers.pptx_parser import PPTXParser
from app.parsers.sheet_image_parsers import ImageParser, TextParser, XLSXParser

class ParserDispatcher:
    _parsers: Dict[str, BaseParser] = {
        "pdf": PDFParser(),
        "docx": DOCXParser(),
        "pptx": PPTXParser(),
        "xlsx": XLSXParser(),
        "png": ImageParser("png", "image/png"),
        "jpeg": ImageParser("jpeg", "image/jpeg"),
        "webp": ImageParser("webp", "image/webp"),
        # WO-B01-S02 FIX-03 (T1): text family via the existing text_engine
        "text": TextParser("text"),
        "csv": TextParser("csv"),
    }

    @classmethod
    def get_parser(cls, doc_type: str) -> BaseParser:
        parser = cls._parsers.get(doc_type.lower())
        if not parser:
            raise ValueError(f"No parser registered for document type: {doc_type}")
        return parser
