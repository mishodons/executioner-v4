from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum
from typing import Optional

from pydantic import BaseModel

from core.config import settings as global_settings
from core.models import Setup, TradeSide


class TriggerAction(str, Enum):
    NONE = "none"
    CROSSED = "crossed"
    TRIGGER = "trigger"
    EXPIRE = "expire"


class TriggerResult(BaseModel):
    action: TriggerAction
    wick_extreme: Optional[float] = None
    crossed_at: Optional[datetime] = None
    # V4: breach metrics forwarded to OrderManager for v4_metrics capture
    time_below_seconds: Optional[float] = None
    cvd_change: Optional[float] = None   # net CVD during breach; positive = hidden absorption


def get_candle_open_time(timestamp: datetime, interval_minutes: int = 60) -> datetime:
    """Floor a timestamp to the nearest candle boundary."""
    total_minutes = timestamp.hour * 60 + timestamp.minute
    candle_start_minutes = (total_minutes // interval_minutes) * interval_minutes
    return timestamp.replace(
        hour=candle_start_minutes // 60,
        minute=candle_start_minutes % 60,
        second=0,
        microsecond=0,
    )


class TriggerDetector:
    """
    Stateful per-setup trigger detector.

    Create one instance when a setup is ARMED.
    Feed every price tick via on_price_tick().
    Destroy when the setup reaches a terminal state.

    State transitions handled here:
      ARMED → CROSSED → WAITING_FOR_REENTRY → TRIGGERED / EXPIRED

    V4 additions:
    - CVD accumulation: accumulates net buy/sell volume during the breach window
    - Delta Trap kill-switch: if net CVD is negative at reclaim, the move is
      unconfirmed (price went up on net selling) → EXPIRE instead of TRIGGER
    - Breach timing: records time_below_seconds for conviction scoring
    """

    def __init__(self, setup: Setup, settings=None) -> None:
        side_str = setup.side if isinstance(setup.side, str) else setup.side.value
        self.setup_id = setup.id
        self.symbol = setup.symbol
        self.side = side_str
        self.liquidity_level = setup.liquidity_level

        # Allow per-instance settings injection (used by backtester for permutations).
        # Falls back to the module-level singleton so live engine is unaffected.
        self._settings = settings if settings is not None else global_settings

        self._watching: bool = True
        self._crossed: bool = False
        self._wick_extreme: Optional[float] = None
        self._cross_candle: Optional[datetime] = None
        self._crossed_at: Optional[datetime] = None

        # V4: CVD accumulator — tracks net buy volume minus sell volume during breach
        self._cvd_accumulator: float = 0.0

        # Restore state if setup was already crossed (e.g. after reconcile)
        from core.models import SetupState
        state = SetupState(setup.state)
        if state in (SetupState.CROSSED, SetupState.WAITING_FOR_REENTRY):
            self._crossed = True
            self._wick_extreme = setup.wick_extreme
            self._cross_candle = setup.validity_candle

    def on_price_tick(
        self,
        price: float,
        timestamp: datetime,
        trade_side: Optional[str] = None,
        trade_size: Optional[float] = None,
    ) -> TriggerResult:
        if not self._watching:
            return TriggerResult(action=TriggerAction.NONE)

        if not self._crossed:
            return self._check_cross(price, timestamp)
        else:
            return self._check_reentry(price, timestamp, trade_side, trade_size)

    def _check_cross(self, price: float, timestamp: datetime) -> TriggerResult:
        if self.side == TradeSide.SHORT.value:
            crossed = price > self.liquidity_level
        else:
            crossed = price < self.liquidity_level

        if not crossed:
            return TriggerResult(action=TriggerAction.NONE)

        self._crossed = True
        self._wick_extreme = price
        self._cross_candle = get_candle_open_time(timestamp)
        self._crossed_at = timestamp
        self._cvd_accumulator = 0.0  # reset accumulator at breach start

        if (
            self._settings.bad_filter_enabled
            and self._settings.bad_filter_min_overshoot > 0
        ):
            overshoot = abs(price - self.liquidity_level)
            if overshoot < self._settings.bad_filter_min_overshoot:
                self._watching = False
                return TriggerResult(action=TriggerAction.EXPIRE)

        return TriggerResult(
            action=TriggerAction.CROSSED,
            wick_extreme=self._wick_extreme,
            crossed_at=self._crossed_at,
        )

    def _check_reentry(
        self,
        price: float,
        timestamp: datetime,
        trade_side: Optional[str],
        trade_size: Optional[float],
    ) -> TriggerResult:
        # Track wick extreme
        if self._wick_extreme is not None:
            if self.side == TradeSide.SHORT.value:
                self._wick_extreme = max(self._wick_extreme, price)
            else:
                self._wick_extreme = min(self._wick_extreme, price)

        # Accumulate CVD during breach window
        if trade_size is not None and trade_size > 0 and trade_side is not None:
            # Hyperliquid convention: "B" = buyer-initiated, "A" = sell aggressor
            if trade_side == "B":
                self._cvd_accumulator += trade_size
            else:
                self._cvd_accumulator -= trade_size

        # Check candle-window expiry
        if self._cross_candle is not None:
            window_end = self._cross_candle + timedelta(
                hours=self._settings.reentry_candle_window
            )
            current_candle = get_candle_open_time(timestamp)
            if current_candle >= window_end:
                self._watching = False
                return TriggerResult(
                    action=TriggerAction.EXPIRE,
                    wick_extreme=self._wick_extreme,
                )

        # Check time-based sweep expiry (bad_filter_max_sweep_seconds)
        if (
            self._settings.bad_filter_enabled
            and self._settings.bad_filter_max_sweep_seconds > 0
            and self._crossed_at is not None
        ):
            elapsed = (timestamp - self._crossed_at).total_seconds()
            if elapsed > self._settings.bad_filter_max_sweep_seconds:
                self._watching = False
                return TriggerResult(
                    action=TriggerAction.EXPIRE,
                    wick_extreme=self._wick_extreme,
                )

        # Check reclaim condition
        if self.side == TradeSide.SHORT.value:
            reentered = price <= self.liquidity_level
        else:
            reentered = price >= self.liquidity_level

        if not reentered:
            return TriggerResult(action=TriggerAction.NONE, wick_extreme=self._wick_extreme)

        # --- Delta Trap Kill-Switch ---
        # Price reclaimed the level, but if net CVD diverges negatively → unconfirmed move → EXPIRE
        required_cvd = getattr(self._settings, 'cvd_threshold', 0.0)
        is_delta_trap = (
            (self.side == TradeSide.SHORT.value and self._cvd_accumulator < required_cvd) or
            (self.side == TradeSide.LONG.value and self._cvd_accumulator > -required_cvd)  # For longs, we want negative CVD
        )

        if is_delta_trap:
            self._watching = False
            return TriggerResult(
                action=TriggerAction.EXPIRE,
                wick_extreme=self._wick_extreme,
            )

        # Valid trigger — compute breach timing
        time_below = (
            (timestamp - self._crossed_at).total_seconds()
            if self._crossed_at is not None
            else None
        )

        self._watching = False
        return TriggerResult(
            action=TriggerAction.TRIGGER,
            wick_extreme=self._wick_extreme,
            time_below_seconds=time_below,
            cvd_change=self._cvd_accumulator,
        )
