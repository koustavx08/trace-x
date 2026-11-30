from fastapi import APIRouter, Depends

from src.ai import ai_router
from src.auth import require_analyst

from .analysis import router as analysis_router
from .auth import router as auth_router
from .cases import router as cases_router
from .forensics import router as forensics_router
from .graph import router as graph_router
from .health import router as health_router
from .investigations import router as investigations_router
from .reports import router as reports_router
from .risk import router as risk_router
from .wallets import router as wallets_router

api_router = APIRouter()

# Only the health probes and the sign-in routes are reachable without a token;
# `auth_router` protects its own account-management routes.
api_router.include_router(health_router, tags=["health"])
api_router.include_router(auth_router)

# Everything that reads or changes investigation data needs a signed-in user
# with an investigation role. Routes with wider effects (deletion, global
# re-scoring, entity sync) additionally require a supervisor or administrator.
for data_router in (
    cases_router,
    wallets_router,
    investigations_router,
    reports_router,
    analysis_router,
    graph_router,
    risk_router,
    forensics_router,
    ai_router,
):
    api_router.include_router(data_router, dependencies=[Depends(require_analyst)])
