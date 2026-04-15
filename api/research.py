from fastapi import APIRouter, HTTPException
from typing import List, Optional
import logging
from datetime import datetime

from pydantic import BaseModel

from core.models import HandpickedSweep
from core.database import save_handpicked_sweep, load_all_handpicked_sweeps, delete_handpicked_sweep, patch_handpicked_sweep_meta

router = APIRouter(prefix="/research", tags=["research"])
logger = logging.getLogger(__name__)

def infer_session(dt: datetime) -> str:
    """Approximate global trading session based on UTC timestamp."""
    h = dt.hour
    if 13 <= h < 22:
        return "New York"
    elif 7 <= h < 16:
        return "London"
    else:
        return "Asia"

@router.post("/sweeps", response_model=HandpickedSweep)
async def create_handpicked_sweep(sweep: HandpickedSweep):
    logger.info("Saving handpicked sweep for %s", sweep.symbol)
    try:
        # Auto-detect session if not manually provided
        if not sweep.session_tag:
            sweep.session_tag = infer_session(sweep.timestamp_start)
            
        save_handpicked_sweep(sweep)
        return sweep
    except Exception as e:
        logger.error("Failed to save handpicked sweep: %s", e)
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/sweeps", response_model=List[HandpickedSweep])
async def get_handpicked_sweeps():
    return load_all_handpicked_sweeps()

@router.delete("/sweeps/{sweep_id}")
async def delete_sweep(sweep_id: str):
    delete_handpicked_sweep(sweep_id)
    return {"status": "deleted"}


class SweepMetaPatch(BaseModel):
    meta: dict


@router.patch("/sweeps/{sweep_id}/meta")
async def patch_sweep_meta(sweep_id: str, body: SweepMetaPatch):
    """Patch the meta (features) of an existing sweep — used by the re-extract flow."""
    try:
        patch_handpicked_sweep_meta(sweep_id, body.meta)
        return {"status": "updated"}
    except Exception as e:
        logger.error("Failed to patch sweep meta: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
