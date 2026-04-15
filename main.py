"""
Trading Executioner v3 — FastAPI entry point.

Start with:
    uvicorn main:app --host 0.0.0.0 --port 8000 --reload

The engine runs as asyncio background tasks in FastAPI's own event loop.
No daemon threads, no queue.Queue. HTTP handlers call engine functions directly.

Architecture invariants:
  1. Engine tasks always run in FastAPI's asyncio event loop — no threads.
  2. Every state write goes through state_machine.transition() → save_setup_and_audit().
  3. asyncio.create_task(execute_entry()) always acquires the semaphore first.
  4. cancel_all_orders() is always wrapped with asyncio.timeout(10).
  5. Price snapshots go to price_snapshots table only (not audit_log).
  6. PAPER_MODE defaults to True.
  7. All state changes go through state_machine.transition().
"""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from core.config import settings
from engine.engine_runner import EngineState, start_engine_tasks, stop_engine_tasks
from api.setups import router as setups_router
from api.ws import router as ws_router
from api.research import router as research_router

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Application lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start engine on boot; stop cleanly on shutdown."""
    engine = EngineState()
    app.state.engine = engine
    await start_engine_tasks(engine)
    try:
        yield
    finally:
        await stop_engine_tasks(engine)


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Trading Executioner",
    version="3.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    # allow_credentials cannot be True when allow_origins=["*"]
    allow_credentials=settings.cors_origins != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# API routes
app.include_router(setups_router, prefix="/api")
app.include_router(research_router, prefix="/api")
app.include_router(ws_router)

# Serve React frontend in production (frontend/dist must exist)
_frontend_dist = os.path.join(os.path.dirname(__file__), "frontend", "dist")
if os.path.isdir(_frontend_dist):
    app.mount("/", StaticFiles(directory=_frontend_dist, html=True), name="frontend")
    logger.info("Serving React frontend from %s", _frontend_dist)
