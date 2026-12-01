import pytest
from app.config import settings
from app.core.database import init_db

TEST_SERVICE_TOKEN = "test-only-agtools-service-token-0123456789"
# Set before any test module builds its auth headers at import time.
settings.SERVICE_TOKEN = TEST_SERVICE_TOKEN

@pytest.fixture(autouse=True)
def setup_test_environment(tmp_path):
    """Automatically setups an isolated temporary database and storage for every test."""
    settings.DATA_DIR = tmp_path / "data"
    settings.DOCUMENTS_DIR = tmp_path / "data" / "documents"
    settings.DATABASE_PATH = tmp_path / "data" / "test_metadata.sqlite3"
    settings.init_directories()
    init_db()
    # WO-R3.1: AGTools has no built-in token any more; tests use an explicit test-only one.
    previous_token = settings.SERVICE_TOKEN
    settings.SERVICE_TOKEN = TEST_SERVICE_TOKEN
    yield
    settings.SERVICE_TOKEN = previous_token
