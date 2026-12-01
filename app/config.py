import os
from pathlib import Path
from typing import Optional

class Settings:
    PROJECT_NAME: str = "HD2Lab Document Intelligence Service"
    PROJECT_VERSION: str = "2.0.0"
    API_V1_STR: str = "/api/v1"
    
    # Environment mode: 'development', 'test', 'production'
    ENV: str = os.getenv("APP_ENV", "development")
    
    # Base directory
    BASE_DIR: Path = Path(__file__).resolve().parent.parent
    
    # Storage paths (Work Order 7: configurable, not hardcoded)
    DATA_DIR: Path = Path(os.getenv("HD2_DATA_DIR", str(BASE_DIR / "data")))
    DOCUMENTS_DIR: Path = DATA_DIR / "documents"
    DATABASE_PATH: Path = DATA_DIR / "metadata.sqlite3"
    
    # Authentication & Access Control (Work Order A-2)
    # WO-R3.1 WO-09: no built-in token. Unset (or the retired published default) means every
    # authenticated call is refused -- a deployment that forgets the token fails closed.
    SERVICE_TOKEN: str = os.getenv("DOCUMENT_SERVICE_TOKEN", "")
    AUTH_REQUIRED: bool = os.getenv("AUTH_REQUIRED", "true").lower() in ("true", "1", "yes")
    BYPASS_AUTH_IN_DEV: bool = os.getenv("BYPASS_AUTH_IN_DEV", "false").lower() in ("true", "1", "yes")
    
    # Security limits (Work Order 11 & A-4)
    MAX_FILE_SIZE_BYTES: int = 100 * 1024 * 1024  # 100 MB
    MAX_PAGES_LIMIT: int = 500
    MAX_ZIP_ENTRIES: int = 10000
    MAX_ZIP_UNCOMPRESSED_BYTES: int = 500 * 1024 * 1024  # 500 MB
    MAX_ZIP_RATIO: int = 100
    PARSING_TIMEOUT_SECONDS: int = int(os.getenv("PARSING_TIMEOUT_SECONDS", "300"))  # 5 minutes
    MAX_CONCURRENT_JOBS: int = int(os.getenv("MAX_CONCURRENT_JOBS", "4"))
    
    # Chunking defaults (Work Order 8 & B-5)
    CHUNK_TARGET_TOKENS: int = 1000
    CHUNK_MAX_TOKENS: int = 1500
    CHUNK_OVERLAP_TOKENS: int = 100
    
    # LibreOffice Path
    LIBREOFFICE_PATH: Optional[str] = os.getenv("LIBREOFFICE_PATH", None)

    # R21 Document & Knowledge Engine (dk/v1 contract)
    KNOWLEDGE_ENABLED: bool = os.getenv("KNOWLEDGE_ENABLED", "true").lower() in ("true", "1", "yes")
    KNOWLEDGE_DIR: Path = Path(os.getenv("HD2_KNOWLEDGE_DIR", str(DATA_DIR / "knowledge")))
    KNOWLEDGE_MAX_READ_CHARS: int = int(os.getenv("KNOWLEDGE_MAX_READ_CHARS", "400000"))
    KNOWLEDGE_MAX_ROWS: int = int(os.getenv("KNOWLEDGE_MAX_ROWS", "5000"))
    KNOWLEDGE_MAX_CELLS: int = int(os.getenv("KNOWLEDGE_MAX_CELLS", "50000"))
    KNOWLEDGE_MAX_REVISIONS: int = int(os.getenv("KNOWLEDGE_MAX_REVISIONS", "20"))
    # Vision: the model name is never hard-coded. A capability file is written by the
    # deployment (Gateway-sourced) and read at request time; when absent, Vision is
    # reported unavailable and OCR/text fallback is used instead.
    KNOWLEDGE_VISION_CAPABILITY_FILE: Optional[str] = os.getenv("KNOWLEDGE_VISION_CAPABILITY_FILE", None)
    # R21 FIX-03: the actual runtime call. The Gateway route decides the model (never a name
    # here); without these the analyzer is not bound and Vision reports `analyzer_not_bound`.
    KNOWLEDGE_VISION_GATEWAY_URL: str = os.getenv(
        "KNOWLEDGE_VISION_GATEWAY_URL", os.getenv("AGTOOLS_GATEWAY_URL", "")
    )
    # WO-R3.1 WO-09: no product route baked into the engine; unset means vision is not configured.
    KNOWLEDGE_VISION_GATEWAY_ROUTE: str = os.getenv("KNOWLEDGE_VISION_GATEWAY_ROUTE", "")
    KNOWLEDGE_VISION_GATEWAY_TOKEN: str = os.getenv("KNOWLEDGE_VISION_GATEWAY_TOKEN", "")
    KNOWLEDGE_VISION_TIMEOUT_SECONDS: float = float(os.getenv("KNOWLEDGE_VISION_TIMEOUT_SECONDS", "60"))
    KNOWLEDGE_OCR_ENABLED: bool = os.getenv("KNOWLEDGE_OCR_ENABLED", "false").lower() in ("true", "1", "yes")
    # WO-R3.2 item 5: Tesseract settings. Languages use Tesseract's names ("kor+eng"); every one must
    # be installed or OCR reports itself unavailable instead of reading Korean as Latin noise.
    KNOWLEDGE_OCR_LANGUAGES: str = os.getenv("KNOWLEDGE_OCR_LANGUAGES", "eng")
    KNOWLEDGE_OCR_TESSERACT_CMD: str = os.getenv("KNOWLEDGE_OCR_TESSERACT_CMD", "")
    KNOWLEDGE_OCR_DPI: int = int(os.getenv("KNOWLEDGE_OCR_DPI", "300"))
    # Tesseract page segmentation. 4 (one column of variable-size text) keeps every line of a
    # scanned Korean page; the automatic mode 3 dropped lines in the WO-R3.2 kor+eng verification.
    KNOWLEDGE_OCR_PSM: str = os.getenv("KNOWLEDGE_OCR_PSM", "4")
    KNOWLEDGE_OCR_TIMEOUT_SECONDS: float = float(os.getenv("KNOWLEDGE_OCR_TIMEOUT_SECONDS", "120"))

    def init_directories(self) -> None:
        self.DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.KNOWLEDGE_DIR.mkdir(parents=True, exist_ok=True)

settings = Settings()
