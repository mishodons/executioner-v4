from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from typing import Optional, Union
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class SetupState(str, Enum):
    DRAFT = "draft"
    ARMED = "armed"
    CROSSED = "crossed"
    WAITING_FOR_REENTRY = "waiting_for_reentry"
    TRIGGERED = "triggered"
    PENDING_ENTRY = "pending_entry"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    STOP_PLACED = "stop_placed"
    TAKE_PROFITS_PLACED = "take_profits_placed"
    OPEN = "open"
    TP1_HIT = "tp1_hit"
    TP2_HIT = "tp2_hit"
    TP3_HIT = "tp3_hit"
    STOPPED = "stopped"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    REJECTED = "rejected"
    ERROR = "error"


TERMINAL_STATES = {
    SetupState.STOPPED,
    SetupState.CANCELLED,
    SetupState.EXPIRED,
    SetupState.REJECTED,
    SetupState.ERROR,
}

ACTIVE_STATES = {
    SetupState.ARMED,
    SetupState.CROSSED,
    SetupState.WAITING_FOR_REENTRY,
    SetupState.TRIGGERED,
    SetupState.PENDING_ENTRY,
    SetupState.FILLED,
    SetupState.PARTIALLY_FILLED,
    SetupState.STOP_PLACED,
    SetupState.TAKE_PROFITS_PLACED,
    SetupState.OPEN,
    SetupState.TP1_HIT,
    SetupState.TP2_HIT,
    SetupState.TP3_HIT,
}


class TradeSide(str, Enum):
    LONG = "long"
    SHORT = "short"


class SweepOutcome(str, Enum):
    TRUE_SWEEP = "true_sweep"
    FAILED_SWEEP = "failed_sweep"


class HandpickedSweep(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    created_at: datetime = Field(default_factory=datetime.utcnow)
    symbol: str
    timestamp_start: datetime
    timestamp_end: datetime
    liquidity_level: float
    outcome_tag: SweepOutcome
    session_tag: Optional[str] = None
    meta: Optional[dict] = None


class V4Metrics(BaseModel):
    """Quantitative metrics captured at trade entry for AI-assisted analysis."""
    wick_to_body_ratio: Optional[float] = None   # abs(wick_extreme - level) / abs(candle_open - candle_close)
    volume_spike: Optional[float] = None          # breach_candle_volume / mean(prior_20_candle_volumes)
    cvd_divergence: Optional[float] = None        # net CVD (buy - sell volume) during breach; positive = hidden absorption
    time_below_seconds: Optional[float] = None    # seconds price spent below/above level before reclaim
    conviction: str = "LOW"                       # "HIGH" | "LOW"
    mfe: Optional[float] = None                   # Max Favorable Excursion from entry (price units)
    mae: Optional[float] = None                   # Max Adverse Excursion from entry (price units, negative for longs)
    params_snapshot: Optional[dict] = None        # active filter config at entry time (for post-hoc querying)


class Setup(BaseModel):
    model_config = ConfigDict(use_enum_values=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    symbol: str
    side: TradeSide
    liquidity_level: float
    dollar_risk: float
    state: SetupState = SetupState.DRAFT

    # Populated during sweep detection
    wick_extreme: Optional[float] = None
    validity_candle: Optional[datetime] = None  # 1H candle open when cross detected

    # Populated after fill
    entry_price_actual: Optional[float] = None
    stop_price: Optional[float] = None
    position_size: Optional[float] = None

    # TP levels (computed from actual fill price)
    tp1_price: Optional[float] = None
    tp2_price: Optional[float] = None
    tp3_price: Optional[float] = None
    tp1_size: Optional[float] = None
    tp2_size: Optional[float] = None
    tp3_size: Optional[float] = None
    tp1_hit: bool = False
    tp2_hit: bool = False
    tp3_hit: bool = False

    # Exchange order IDs
    hl_order_id_entry: Optional[str] = None
    hl_order_id_sl: Optional[str] = None
    hl_order_id_tp1: Optional[str] = None
    hl_order_id_tp2: Optional[str] = None
    hl_order_id_tp3: Optional[str] = None

    # Outcome
    realized_pnl: Optional[float] = None

    # Timestamps
    armed_at: Optional[datetime] = None
    triggered_at: Optional[datetime] = None
    filled_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None

    paper_mode: bool = True
    error_message: Optional[str] = None
    meta: Optional[dict] = None

    # V4 analytics
    v4_metrics: Optional[dict] = None      # serialised V4Metrics; use V4Metrics.model_validate(setup.v4_metrics)
    chart_snapshot: Optional[list] = None  # list of OHLCV dicts: [{t, o, h, l, c, v}, ...]

    def r_multiple(self) -> Optional[float]:
        """Realized R-multiple. Positive = winner, negative = loser."""
        if self.realized_pnl is None or self.dollar_risk == 0:
            return None
        return self.realized_pnl / self.dollar_risk


class PriceUpdate(BaseModel):
    symbol: str
    price: float
    timestamp: datetime
    # V4: aggressor side and size from the trades WebSocket feed
    trade_side: Optional[str] = None   # "B" (buy) or "A" (sell) — Hyperliquid convention
    trade_size: Optional[float] = None  # trade size in base asset units


class AuditEvent(BaseModel):
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    setup_id: Optional[str] = None
    event_type: str  # "state_transition" | "order_placed" | "fill" | "error" | "system"
    from_state: Optional[str] = None
    to_state: Optional[str] = None
    payload: Optional[dict] = None
    source: str  # "engine" | "user" | "reconciler" | "feed_manager"


class TPLevels(BaseModel):
    tp1_price: float
    tp2_price: float
    tp3_price: float
    tp1_size: float
    tp2_size: float
    tp3_size: float


# ---------------------------------------------------------------------------
# WebSocket event models — streamed to the React frontend
# ---------------------------------------------------------------------------

class WSEventType(str, Enum):
    PRICE_TICK = "price_tick"
    SETUP_UPDATED = "setup_updated"
    HEARTBEAT = "heartbeat"
    ENGINE_STATUS = "engine_status"


class WSPriceTick(BaseModel):
    type: str = WSEventType.PRICE_TICK
    symbol: str
    price: float
    timestamp: str  # ISO string — avoids datetime serialisation edge cases


class WSSetupUpdated(BaseModel):
    type: str = WSEventType.SETUP_UPDATED
    setup: Setup


class WSHeartbeat(BaseModel):
    type: str = WSEventType.HEARTBEAT
    ts: str  # ISO string
    paper_mode: bool
    active_setups: int


class WSEngineStatus(BaseModel):
    type: str = WSEventType.ENGINE_STATUS
    running: bool
    message: str = ""
