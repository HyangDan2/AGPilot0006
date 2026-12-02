from fastapi import APIRouter

from app.config import settings
from app.api.v1.documents import router as documents_router
from app.api.v1.docx_tools import router as docx_tools_router
from app.api.v1.embedding_settings import router as embedding_settings_router
from app.api.v1.knowledge import router as knowledge_router
from app.api.v1.r3_office import router as r3_office_router
from app.api.v1.render import router as render_router
from app.api.v1.search_engine import router as search_engine_router
from app.api.v1.tool_manifest import router as tool_manifest_router
from app.api.v1.web_fetch import router as web_fetch_router
from app.api.v1.verification import router as verification_router

api_router = APIRouter()
api_router.include_router(documents_router)
api_router.include_router(docx_tools_router)
api_router.include_router(embedding_settings_router)
# R21: additive `dk/v1` document knowledge surface. The legacy endpoints above are unchanged.
if bool(getattr(settings, "KNOWLEDGE_ENABLED", True)):
    api_router.include_router(knowledge_router)
    # R21 FIX-06: the R3 office capability surface reuses the same engines.
    api_router.include_router(r3_office_router)
# WO-PRERELEASE-01 WP-09: structured Office previews and PDF export.
api_router.include_router(render_router)
# WO-R33 WP-06: render & capture, deterministic checks, vision judge.
api_router.include_router(verification_router)
api_router.include_router(search_engine_router)
api_router.include_router(tool_manifest_router)
api_router.include_router(web_fetch_router)
