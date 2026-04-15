from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Callable, Coroutine, Optional

import core.database as db
import core.state_machine as sm
from core.config import Settings
from core.exceptions import OrderPlacementError, RiskValidationError
from core.models import AuditEvent, Setup, SetupState, TradeSide, V4Metrics
from engine.position_sizer import compute_position_size, compute_tp_levels
from hyperliquid.client import HyperliquidClient

logger = logging.getLogger(__name__)

# Exchange precision defaults — real values fetched from HL metadata in future
_DEFAULT_MIN_SIZE = 0.0001
_DEFAULT_INCREMENT = 0.0001

# Retry settings for exchange API calls
_ORDER_MAX_ATTEMPTS = 3
_ORDER_RETRY_BASE_DELAY = 1.0  # seconds; doubles on each retry (1s → 2s)

# Explicit TP order-id field → hit-flag mapping (no fragile string manipulation)
_TP_ORDER_TO_HIT: dict[str, str] = {
    "hl_order_id_tp1": "tp1_hit",
    "hl_order_id_tp2": "tp2_hit",
    "hl_order_id_tp3": "tp3_hit",
}

# V4 conviction thresholds
_HIGH_CONVICTION_MAX_SECONDS = 60.0      # breach must resolve in < 60s
_HIGH_CONVICTION_MIN_VOLUME_SPIKE = 1.0  # breach candle must be 1× average volume (lab-optimized)


async def _retry_api_call(
    call_fn: Callable[[], Coroutine],
    label: str,
    max_attempts: int = _ORDER_MAX_ATTEMPTS,
    base_delay: float = _ORDER_RETRY_BASE_DELAY,
) -> dict:
    """
    Retry an async API call with exponential back-off.

    Raises the last exception if all attempts fail.
    Non-retryable errors (RiskValidationError) are raised immediately.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await call_fn()
        except RiskValidationError:
            raise  # never retry risk errors — they are deterministic
        except Exception as exc:
            last_exc = exc
            if attempt < max_attempts:
                delay = base_delay * (2 ** (attempt - 1))
                logger.warning(
                    "API call %s attempt %d/%d failed: %s — retrying in %.1fs",
                    label, attempt, max_attempts, exc, delay,
                )
                await asyncio.sleep(delay)
            else:
                logger.error(
                    "API call %s failed after %d attempts: %s",
                    label, max_attempts, exc,
                )
    raise last_exc  # type: ignore[misc]


class OrderManager:
    def __init__(self, client: HyperliquidClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings

    # ------------------------------------------------------------------
    # Entry
    # ------------------------------------------------------------------

    async def execute_entry(
        self,
        setup: Setup,
        time_below_seconds: Optional[float] = None,
        cvd_change: Optional[float] = None,
    ) -> Setup:
        """
        TRIGGERED → PENDING_ENTRY → FILLED → STOP_PLACED → TAKE_PROFITS_PLACED → OPEN

        V4 additions:
        - time_below_seconds and cvd_change forwarded from TriggerDetector
        - _capture_v4_metrics() called after fill to store chart snapshot and metrics
        If any step fails, transitions to ERROR and attempts to close the position.
        """
        setup = sm.transition(setup, SetupState.PENDING_ENTRY,
                               payload={"wick_extreme": setup.wick_extreme})

        side_str = setup.side if isinstance(setup.side, str) else setup.side.value
        entry_side = TradeSide(side_str)

        # ------ Risk validation ------
        try:
            wick = setup.wick_extreme
            if wick is None:
                raise RiskValidationError("wick_extreme is None at entry — cannot compute position size")

            approx_entry = await self._client.get_current_price(setup.symbol)
            size = compute_position_size(
                setup.dollar_risk, approx_entry, wick,
                _DEFAULT_MIN_SIZE, _DEFAULT_INCREMENT,
            )
        except RiskValidationError as exc:
            logger.warning("Setup %s rejected by risk engine: %s", setup.id, exc)
            return sm.transition(setup, SetupState.REJECTED, payload={"reason": str(exc)})

        # ------ Place market order (with retry) ------
        try:
            result = await _retry_api_call(
                lambda: self._client.place_market_order(
                    symbol=setup.symbol,
                    side=entry_side,
                    size=size,
                ),
                label=f"market_entry:{setup.id}",
            )
        except Exception as exc:
            logger.error("Entry order failed for setup %s: %s", setup.id, exc, exc_info=True)
            return sm.transition(
                setup, SetupState.ERROR,
                payload={"error": str(exc), "stage": "entry_order"},
            )

        if result.get("status") != "ok" or not result.get("filled_price"):
            return sm.transition(
                setup, SetupState.REJECTED,
                payload={"reason": "order_not_filled", "result": result},
            )

        fill_price = float(result["filled_price"])
        stop_price = float(setup.wick_extreme)  # type: ignore[arg-type]

        try:
            exact_size = compute_position_size(
                setup.dollar_risk, fill_price, stop_price,
                _DEFAULT_MIN_SIZE, _DEFAULT_INCREMENT,
            )
        except RiskValidationError:
            exact_size = size

        tp = compute_tp_levels(
            side=entry_side,
            entry_price=fill_price,
            stop_price=stop_price,
            position_size=exact_size,
            size_increment=_DEFAULT_INCREMENT,
        )

        # --- V4: Capture metrics and chart snapshot (best-effort, never blocks trade) ---
        v4_metrics_dict, chart_snapshot = await self._capture_v4_metrics(
            setup=setup,
            fill_price=fill_price,
            time_below_seconds=time_below_seconds,
            cvd_change=cvd_change,
        )

        updated = setup.model_copy(update={
            "hl_order_id_entry": result["order_id"],
            "entry_price_actual": fill_price,
            "stop_price": stop_price,
            "position_size": exact_size,
            "tp1_price": tp.tp1_price,
            "tp2_price": tp.tp2_price,
            "tp3_price": tp.tp3_price,
            "tp1_size": tp.tp1_size,
            "tp2_size": tp.tp2_size,
            "tp3_size": tp.tp3_size,
            "v4_metrics": v4_metrics_dict,
            "chart_snapshot": chart_snapshot,
        })
        db.save_setup(updated)

        setup = sm.transition(updated, SetupState.FILLED,
                               payload={"fill_price": fill_price, "size": exact_size})

        db.append_audit_event(AuditEvent(
            setup_id=setup.id,
            event_type="order_placed",
            payload={"type": "entry", "order_id": result["order_id"],
                     "fill_price": fill_price, "size": exact_size},
            source="engine",
        ))
        logger.info("Setup %s FILLED @ %.4f size=%.4f conviction=%s",
                    setup.id, fill_price, exact_size,
                    (v4_metrics_dict or {}).get("conviction", "?"))

        setup = await self.place_stop_loss(setup)
        if SetupState(setup.state) == SetupState.ERROR:
            return setup

        setup = await self.place_take_profits(setup)
        return setup

    # ------------------------------------------------------------------
    # Stop loss
    # ------------------------------------------------------------------

    async def place_stop_loss(self, setup: Setup) -> Setup:
        if setup.hl_order_id_sl:
            logger.debug("SL already placed for setup %s", setup.id)
            return setup

        side_str = setup.side if isinstance(setup.side, str) else setup.side.value
        sl_side = TradeSide.SHORT if side_str == "long" else TradeSide.LONG

        try:
            result = await _retry_api_call(
                lambda: self._client.place_stop_market_order(
                    symbol=setup.symbol,
                    side=sl_side,
                    size=setup.position_size,
                    trigger_price=setup.stop_price,
                ),
                label=f"stop_loss:{setup.id}",
            )
        except Exception as exc:
            logger.critical("CRITICAL: SL placement failed after retries for setup %s: %s", setup.id, exc)
            await self._emergency_close(setup, reason=f"sl_placement_failed: {exc}")
            return sm.transition(
                setup, SetupState.ERROR,
                payload={"error": str(exc), "stage": "stop_loss"},
            )

        updated = setup.model_copy(update={"hl_order_id_sl": result["order_id"]})
        db.save_setup(updated)
        db.append_audit_event(AuditEvent(
            setup_id=setup.id,
            event_type="order_placed",
            payload={"type": "stop_loss", "order_id": result["order_id"],
                     "stop_price": setup.stop_price},
            source="engine",
        ))
        setup = sm.transition(updated, SetupState.STOP_PLACED,
                               payload={"stop_price": setup.stop_price})
        logger.info("Setup %s SL placed @ %.4f", setup.id, setup.stop_price)
        return setup

    # ------------------------------------------------------------------
    # Take profits
    # ------------------------------------------------------------------

    async def place_take_profits(self, setup: Setup) -> Setup:
        side_str = setup.side if isinstance(setup.side, str) else setup.side.value
        tp_side = TradeSide.SHORT if side_str == "long" else TradeSide.LONG

        tps = [
            ("tp1", setup.tp1_price, setup.tp1_size, "hl_order_id_tp1"),
            ("tp2", setup.tp2_price, setup.tp2_size, "hl_order_id_tp2"),
            ("tp3", setup.tp3_price, setup.tp3_size, "hl_order_id_tp3"),
        ]

        placed_ids: dict[str, str] = {}

        for label, price, size, id_field in tps:
            if getattr(setup, id_field):
                continue

            try:
                result = await _retry_api_call(
                    lambda p=price, s=size: self._client.place_limit_order(
                        symbol=setup.symbol,
                        side=tp_side,
                        size=s,
                        price=p,
                        reduce_only=True,
                    ),
                    label=f"{label}:{setup.id}",
                )
                placed_ids[id_field] = result["order_id"]
                db.append_audit_event(AuditEvent(
                    setup_id=setup.id,
                    event_type="order_placed",
                    payload={"type": label, "order_id": result["order_id"],
                             "price": price, "size": size},
                    source="engine",
                ))
                logger.info("Setup %s %s placed @ %.4f size=%.4f", setup.id, label.upper(), price, size)
            except Exception as exc:
                logger.error("TP %s placement failed after retries for setup %s: %s", label, setup.id, exc)
                for cancel_id in placed_ids.values():
                    try:
                        await self._client.cancel_order(setup.symbol, cancel_id)
                    except Exception:
                        pass
                return sm.transition(
                    setup, SetupState.ERROR,
                    payload={"error": str(exc), "stage": f"{label}_placement"},
                )

        if placed_ids:
            updated = setup.model_copy(update=placed_ids)
            db.save_setup(updated)
            setup = sm.transition(updated, SetupState.TAKE_PROFITS_PLACED)
            setup = sm.transition(setup, SetupState.OPEN)

        return setup

    # ------------------------------------------------------------------
    # Fill handlers
    # ------------------------------------------------------------------

    async def handle_tp_fill(self, setup: Setup, which_tp: int) -> Setup:
        tp_state_map = {1: SetupState.TP1_HIT, 2: SetupState.TP2_HIT, 3: SetupState.TP3_HIT}
        to_state = tp_state_map[which_tp]

        updated = setup.model_copy(update={f"tp{which_tp}_hit": True})
        db.save_setup(updated)

        setup = sm.transition(updated, to_state, payload={"tp": which_tp})
        logger.info("Setup %s TP%s HIT", setup.id, which_tp)

        if which_tp == 3:
            # Validate that TP1 and TP2 were actually hit before declaring full close.
            if not setup.tp1_hit:
                logger.warning(
                    "Setup %s TP3 hit but TP1 was never recorded — "
                    "exchange may have cancelled it. PnL accounting may be wrong.",
                    setup.id,
                )
                db.append_audit_event(AuditEvent(
                    setup_id=setup.id,
                    event_type="system",
                    payload={"action": "tp_sequence_warning",
                             "detail": "tp3_hit_without_tp1"},
                    source="engine",
                ))
            if not setup.tp2_hit:
                logger.warning(
                    "Setup %s TP3 hit but TP2 was never recorded — "
                    "exchange may have cancelled it. PnL accounting may be wrong.",
                    setup.id,
                )
                db.append_audit_event(AuditEvent(
                    setup_id=setup.id,
                    event_type="system",
                    payload={"action": "tp_sequence_warning",
                             "detail": "tp3_hit_without_tp2"},
                    source="engine",
                ))

            await self._cancel_sl(setup)
            realized = self._compute_realized_pnl(setup)

            # V4: compute MFE/MAE and merge into existing metrics
            updated_with_close = setup.model_copy(update={"closed_at": datetime.utcnow()})
            metrics = self._compute_mfe_mae(updated_with_close)

            final = updated_with_close.model_copy(update={
                "realized_pnl": realized,
                "v4_metrics": metrics,
            })
            db.save_setup(final)
            setup = sm.transition(final, SetupState.STOPPED,
                                  payload={"reason": "all_tps_hit", "realized_pnl": realized})
            logger.info("Setup %s fully closed via TPs. PnL=%.2f", setup.id, realized or 0)

        return setup

    async def handle_stop_fill(self, setup: Setup) -> Setup:
        # Use explicit map — no fragile string manipulation
        for order_field, hit_field in _TP_ORDER_TO_HIT.items():
            oid = getattr(setup, order_field)
            if oid and not getattr(setup, hit_field, False):
                try:
                    await self._client.cancel_order(setup.symbol, oid)
                except Exception:
                    pass

        realized = self._compute_realized_pnl(setup)

        # V4: compute MFE/MAE and merge into existing metrics
        updated_with_close = setup.model_copy(update={"closed_at": datetime.utcnow()})
        metrics = self._compute_mfe_mae(updated_with_close)

        updated = updated_with_close.model_copy(update={
            "realized_pnl": realized,
            "v4_metrics": metrics,
        })
        db.save_setup(updated)
        setup = sm.transition(updated, SetupState.STOPPED,
                               payload={"reason": "stop_hit", "realized_pnl": realized})
        logger.info("Setup %s STOPPED. PnL=%.2f", setup.id, realized or 0)
        return setup

    # ------------------------------------------------------------------
    # Kill switch
    # ------------------------------------------------------------------

    async def cancel_all_orders(self, setup: Setup) -> Setup:
        """
        Cancel all open orders for a setup. Wrapped in asyncio.timeout(10) so
        the HTTP handler always gets a response within 10 seconds.

        If the timeout fires, any orders that were not yet confirmed as cancelled
        may still be live on the exchange — this is logged explicitly.
        """
        order_fields = ("hl_order_id_sl", "hl_order_id_tp1", "hl_order_id_tp2", "hl_order_id_tp3")
        cancelled_ids: list[str] = []
        pending_ids: list[str] = [
            oid for f in order_fields
            if (oid := getattr(setup, f))
        ]

        try:
            async with asyncio.timeout(10):
                for field_name in order_fields:
                    oid = getattr(setup, field_name)
                    if oid:
                        try:
                            await self._client.cancel_order(setup.symbol, oid)
                            cancelled_ids.append(oid)
                            pending_ids = [x for x in pending_ids if x != oid]
                        except Exception as exc:
                            logger.warning("Could not cancel order %s: %s", oid, exc)
        except asyncio.TimeoutError:
            logger.error(
                "cancel_all_orders TIMED OUT for setup %s. "
                "Confirmed cancelled: %s. MAY STILL BE LIVE ON EXCHANGE: %s",
                setup.id, cancelled_ids, pending_ids,
            )
            db.append_audit_event(AuditEvent(
                setup_id=setup.id,
                event_type="system",
                payload={
                    "action": "cancel_timeout",
                    "cancelled": cancelled_ids,
                    "possibly_live": pending_ids,
                },
                source="engine",
            ))

        current_state = SetupState(setup.state)
        from core.state_machine import can_transition
        if can_transition(current_state, SetupState.CANCELLED):
            setup = sm.transition(setup, SetupState.CANCELLED,
                                  payload={"reason": "manual_kill_switch",
                                           "possibly_live_orders": pending_ids},
                                  source="user")
        return setup

    # ------------------------------------------------------------------
    # V4: Metric capture
    # ------------------------------------------------------------------

    async def _capture_v4_metrics(
        self,
        setup: Setup,
        fill_price: float,
        time_below_seconds: Optional[float],
        cvd_change: Optional[float],
    ) -> tuple[Optional[dict], Optional[list]]:
        """
        Fetch OHLCV chart snapshot and compute v4 metrics at trade entry.

        Returns (v4_metrics_dict, chart_snapshot_list).
        Both are None-safe — a failure here NEVER blocks the trade.
        """
        try:
            candles = await self._client.get_candles(setup.symbol, "1m", 40)
            
            # Build metrics from trigger data
            metrics = V4Metrics(
                time_below_seconds=time_below_seconds,
                cvd_divergence=cvd_change,
            )

            if candles and setup.validity_candle is not None and setup.wick_extreme is not None:
                # Find the 1m candle that contains the breach moment
                breach_ts_ms = int(setup.validity_candle.timestamp() * 1000)
                breach_candle = None
                for c in candles:
                    if c["t"] <= breach_ts_ms < c["t"] + 60_000:
                        breach_candle = c
                        break
                # Fallback: closest candle by timestamp
                if breach_candle is None:
                    breach_candle = min(candles, key=lambda c: abs(c["t"] - breach_ts_ms))

                # Wick-to-body ratio
                body_size = abs(breach_candle["o"] - breach_candle["c"])
                overshoot = abs(setup.wick_extreme - setup.liquidity_level)
                if body_size > 0:
                    metrics.wick_to_body_ratio = round(overshoot / body_size, 3)

                # Volume spike vs prior candles
                prior_volumes = [c["v"] for c in candles if c["t"] < breach_candle["t"]]
                if prior_volumes:
                    avg_vol = sum(prior_volumes) / len(prior_volumes)
                    if avg_vol > 0:
                        metrics.volume_spike = round(breach_candle["v"] / avg_vol, 3)

            # Conviction scoring
            is_high = (
                time_below_seconds is not None and time_below_seconds < _HIGH_CONVICTION_MAX_SECONDS
                and cvd_change is not None and cvd_change > 0
                and metrics.volume_spike is not None and metrics.volume_spike >= _HIGH_CONVICTION_MIN_VOLUME_SPIKE
            )
            metrics.conviction = "HIGH" if is_high else "LOW"

            # Snapshot the active filter config so each setup records the thresholds in play
            metrics.params_snapshot = {
                "bad_filter_max_sweep_seconds": self._settings.bad_filter_max_sweep_seconds,
                "bad_filter_min_overshoot": self._settings.bad_filter_min_overshoot,
                "reentry_candle_window": self._settings.reentry_candle_window,
                "volume_spike_min": _HIGH_CONVICTION_MIN_VOLUME_SPIKE,
                "cvd_threshold": self._settings.cvd_threshold,
            }

            return metrics.model_dump(), candles if candles else None
            
        except Exception as exc:
            logger.warning("V4: _capture_v4_metrics failed for setup %s: %s", setup.id, exc, exc_info=True)
            return None, None

    def _compute_mfe_mae(self, setup: Setup) -> Optional[dict]:
        """
        Compute Max Favorable/Adverse Excursion from stored price_snapshots.

        Called at trade close (filled_at → closed_at window).
        Returns the updated v4_metrics dict with mfe/mae merged in.
        """
        if setup.entry_price_actual is None or setup.filled_at is None:
            return setup.v4_metrics

        closed_at = setup.closed_at or datetime.utcnow()
        side_str = setup.side if isinstance(setup.side, str) else setup.side.value

        try:
            history = db.load_price_history(setup.symbol, setup.filled_at, closed_at)
        except Exception:
            return setup.v4_metrics

        if not history:
            return setup.v4_metrics

        entry = setup.entry_price_actual
        if side_str == "long":
            mfe = max(price - entry for _, price in history)
            mae = min(price - entry for _, price in history)
        else:
            mfe = max(entry - price for _, price in history)
            mae = min(entry - price for _, price in history)

        # Merge into existing v4_metrics (set at entry)
        existing = dict(setup.v4_metrics) if setup.v4_metrics else {}
        existing["mfe"] = round(mfe, 6)
        existing["mae"] = round(mae, 6)
        return existing

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _emergency_close(self, setup: Setup, reason: str) -> None:
        logger.critical("Emergency close for setup %s: %s", setup.id, reason)
        side_str = setup.side if isinstance(setup.side, str) else setup.side.value
        close_side = TradeSide.SHORT if side_str == "long" else TradeSide.LONG
        try:
            await _retry_api_call(
                lambda: self._client.place_market_order(
                    symbol=setup.symbol,
                    side=close_side,
                    size=setup.position_size or 0,
                    reduce_only=True,
                ),
                label=f"emergency_close:{setup.id}",
                max_attempts=5,
                base_delay=0.5,
            )
            db.append_audit_event(AuditEvent(
                setup_id=setup.id,
                event_type="system",
                payload={"action": "emergency_close", "reason": reason},
                source="engine",
            ))
        except Exception as exc:
            logger.critical("Emergency close ALSO failed for setup %s after retries: %s", setup.id, exc)

    async def _cancel_sl(self, setup: Setup) -> None:
        if setup.hl_order_id_sl:
            try:
                await self._client.cancel_order(setup.symbol, setup.hl_order_id_sl)
            except Exception as exc:
                logger.warning("Could not cancel SL order %s: %s", setup.hl_order_id_sl, exc)

    def _compute_realized_pnl(self, setup: Setup) -> Optional[float]:
        if setup.entry_price_actual is None or setup.position_size is None:
            return None
        side_str = setup.side if isinstance(setup.side, str) else setup.side.value
        stop = setup.stop_price or 0.0
        entry = setup.entry_price_actual
        if side_str == "long":
            pnl_per_unit = stop - entry
        else:
            pnl_per_unit = entry - stop
        return round(pnl_per_unit * setup.position_size, 4)
