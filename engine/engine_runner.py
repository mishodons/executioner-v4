from __future__ import annotations

"""
Engine runner — runs entirely within FastAPI's asyncio event loop.

Architecture:
  - FastAPI lifespan calls start_engine_tasks(state) on boot.
  - Engine tasks (feed, heartbeat) run as asyncio.Tasks in the same loop.
  - HTTP handlers call arm_setup() / cancel_setup() directly — no queue, no threads.
  - WebSocket clients subscribe via state.ws_queues (one asyncio.Queue per client).
  - SQLite is the persistence layer; no shared mutable state between the engine
    and the HTTP layer (both live in the same process/loop, but state mutations
    always go through DB + engine state object).

Architecture invariants (never break):
  1. Engine tasks always run in FastAPI's asyncio event loop — no threads.
  2. Every state write goes through state_machine.transition() → save_setup_and_audit().
  3. asyncio.create_task(execute_entry()) always acquires the semaphore first.
  4. cancel_all_orders() is always wrapped with asyncio.timeout(10).
  5. Price snapshots go to price_snapshots table only (not audit_log).
  6. PAPER_MODE defaults to True.
  7. All state changes go through state_machine.transition().
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import core.database as db
import core.state_machine as sm
from core.config import settings
from core.models import (
    AuditEvent,
    Setup,
    SetupState,
    TradeSide,
    WSHeartbeat,
    WSPriceTick,
    WSSetupUpdated,
    WSEngineStatus,
)
from engine.feed_manager import FeedManager
from engine.order_manager import OrderManager
from engine.paper_engine import PaperEngine
from engine.trigger_detector import TriggerAction, TriggerDetector
from hyperliquid.client import HyperliquidClient
from hyperliquid.reconciler import reconcile

logger = logging.getLogger(__name__)

# Price snapshot throttle — 1 snapshot/sec per symbol to DB; ticks pushed to WS unthrottled
_SNAPSHOT_INTERVAL = 1.0


@dataclass
class EngineState:
    """All mutable engine state, owned by FastAPI app.state.engine."""
    tasks: list[asyncio.Task] = field(default_factory=list)
    ws_queues: list[asyncio.Queue] = field(default_factory=list)
    detectors: dict[str, TriggerDetector] = field(default_factory=dict)
    order_mgr: Optional[OrderManager] = None
    client: Optional[HyperliquidClient] = None
    paper: Optional[PaperEngine] = None
    feed_mgr: Optional[FeedManager] = None
    active_symbols: set[str] = field(default_factory=set)
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(20))
    last_snapshot_time: dict[str, datetime] = field(default_factory=dict)
    running: bool = False


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

async def start_engine_tasks(engine: EngineState) -> None:
    """Called from FastAPI lifespan — starts all background tasks."""
    db.initialize_db()
    db.append_audit_event(AuditEvent(
        event_type="system",
        payload={"action": "engine_start", "paper_mode": settings.paper_mode},
        source="engine",
    ))

    engine.client = HyperliquidClient(settings)
    if settings.paper_mode:
        engine.paper = PaperEngine()
        engine.client.set_paper_engine(engine.paper)

    engine.order_mgr = OrderManager(engine.client, settings)
    engine.feed_mgr = FeedManager()

    # Reconcile before starting the feed
    try:
        await reconcile(engine.client)
    except Exception as exc:
        logger.error("Reconciliation failed: %s", exc)

    # Re-create detectors for setups that survived reconciliation
    for setup in db.load_active_setups():
        state = SetupState(setup.state)
        if state in (SetupState.ARMED, SetupState.CROSSED, SetupState.WAITING_FOR_REENTRY):
            engine.detectors[setup.id] = TriggerDetector(setup)
            engine.active_symbols.add(setup.symbol)

    symbols = list(engine.active_symbols) or ["BTC"]

    async def on_price(update) -> None:
        await _price_dispatcher(update, engine)

    def on_feed_status(connected: bool, message: str) -> None:
        """Called by FeedManager on connect/disconnect — forwarded to all WS clients."""
        notify_subscribers(
            engine,
            WSEngineStatus(running=connected, message=message).model_dump(),
        )
        logger.info("Feed status: connected=%s — %s", connected, message)

    engine.tasks = [
        asyncio.create_task(
            engine.feed_mgr.run(symbols, on_price, engine.client, on_feed_status),
            name="feed",
        ),
        asyncio.create_task(
            _heartbeat_writer(engine),
            name="heartbeat",
        ),
    ]
    engine.running = True
    logger.info("Engine started (paper_mode=%s)", settings.paper_mode)
    notify_subscribers(engine, WSEngineStatus(running=True, message="Engine started").model_dump())


async def stop_engine_tasks(engine: EngineState) -> None:
    """
    Called from FastAPI lifespan on shutdown.

    Graceful shutdown sequence:
      1. Stop accepting new price ticks / triggers.
      2. Give any in-flight entry/TP/SL tasks up to 8 seconds to complete.
      3. Log all positions that are still OPEN so the operator knows what is live.
      4. Cancel background tasks (feed, heartbeat).
      5. Flush and close the database.
    """
    engine.running = False
    notify_subscribers(engine, WSEngineStatus(running=False, message="Engine shutting down").model_dump())

    # --- Wait for in-flight order tasks (entry_*, tp*_*, stop_*) ---
    order_tasks = [
        t for t in asyncio.all_tasks()
        if t.get_name().startswith(("entry_", "tp1_", "tp2_", "tp3_", "stop_"))
    ]
    if order_tasks:
        logger.info(
            "Shutdown: waiting up to 8s for %d in-flight order task(s) to complete...",
            len(order_tasks),
        )
        done, pending = await asyncio.wait(order_tasks, timeout=8.0)
        if pending:
            logger.warning(
                "Shutdown: %d order task(s) did not finish in time — cancelling: %s",
                len(pending), [t.get_name() for t in pending],
            )
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    # --- Log any positions still open so operator can act manually ---
    try:
        open_states = {
            SetupState.FILLED, SetupState.STOP_PLACED, SetupState.TAKE_PROFITS_PLACED,
            SetupState.OPEN, SetupState.TP1_HIT, SetupState.TP2_HIT,
        }
        active = db.load_active_setups()
        live = [s for s in active if SetupState(s.state) in open_states]
        if live:
            logger.critical(
                "SHUTDOWN WITH %d OPEN POSITION(S) — manual review required: %s",
                len(live),
                [
                    {
                        "id": s.id, "symbol": s.symbol, "side": s.side,
                        "state": s.state, "sl": s.hl_order_id_sl,
                        "entry": s.entry_price_actual,
                    }
                    for s in live
                ],
            )
            db.append_audit_event(AuditEvent(
                event_type="system",
                payload={
                    "action": "shutdown_with_open_positions",
                    "count": len(live),
                    "ids": [s.id for s in live],
                },
                source="engine",
            ))
    except Exception:
        pass

    # --- Cancel background tasks ---
    for task in engine.tasks:
        task.cancel()
    if engine.tasks:
        await asyncio.gather(*engine.tasks, return_exceptions=True)
    engine.tasks.clear()

    db.close_db()
    logger.info("Engine stopped cleanly")


# ---------------------------------------------------------------------------
# Arm / cancel — called directly by HTTP handlers (no queue)
# ---------------------------------------------------------------------------

async def arm_setup(engine: EngineState, setup_data: dict) -> Setup:
    """
    Create a new setup, persist it, register trigger detector.
    Called directly by POST /api/setups handler in the same event loop.
    """
    active = db.load_active_setups()
    if len(active) >= settings.max_open_setups:
        raise ValueError(f"max_open_setups ({settings.max_open_setups}) reached")

    setup = Setup(
        symbol=setup_data["symbol"].upper(),
        side=TradeSide(setup_data["side"]),
        liquidity_level=float(setup_data["liquidity_level"]),
        dollar_risk=float(setup_data["dollar_risk"]),
        paper_mode=settings.paper_mode,
    )
    db.save_setup(setup)
    armed = sm.transition(setup, SetupState.ARMED, source="user")
    engine.detectors[armed.id] = TriggerDetector(armed)
    engine.active_symbols.add(armed.symbol)

    logger.info(
        "Setup ARMED: %s %s level=%.4f risk=$%.2f",
        armed.symbol, armed.side, armed.liquidity_level, armed.dollar_risk,
    )
    notify_subscribers(engine, WSSetupUpdated(setup=armed).model_dump(mode="json"))
    return armed


async def cancel_setup(engine: EngineState, setup_id: str) -> Setup:
    """
    Cancel a setup — cancel all exchange orders and transition to CANCELLED.
    Called directly by DELETE /api/setups/{id} handler.
    Returns only when exchange confirms cancellation (or timeout fires).
    """
    setup = db.load_setup(setup_id)
    if setup is None:
        raise ValueError(f"Setup {setup_id} not found")

    engine.detectors.pop(setup_id, None)

    assert engine.order_mgr is not None
    cancelled = await engine.order_mgr.cancel_all_orders(setup)
    logger.info("Setup %s cancelled by user", setup_id)
    notify_subscribers(engine, WSSetupUpdated(setup=cancelled).model_dump(mode="json"))
    return cancelled


# ---------------------------------------------------------------------------
# WebSocket fan-out
# ---------------------------------------------------------------------------

def notify_subscribers(engine: EngineState, event: dict) -> None:
    """Push an event to all connected WebSocket clients (non-blocking)."""
    dead = []
    for q in engine.ws_queues:
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            dead.append(q)
    for q in dead:
        engine.ws_queues.remove(q)


# ---------------------------------------------------------------------------
# Price dispatcher — runs on every price tick
# ---------------------------------------------------------------------------

async def _price_dispatcher(update, engine: EngineState) -> None:
    symbol = update.symbol
    price = update.price
    now = update.timestamp

    # Push raw tick to WebSocket clients immediately (no throttle needed — fast)
    notify_subscribers(engine, WSPriceTick(
        symbol=symbol,
        price=price,
        timestamp=now.isoformat(),
    ).model_dump())

    # Paper engine: notify of price tick (processes pending limit/stop orders)
    if engine.paper is not None:
        fills = engine.paper.on_price_tick(symbol, price, now)
        for fill in fills:
            await _handle_paper_fill(fill, engine)

    # Throttled price snapshot (once per second per symbol) — separate table
    last_snap = engine.last_snapshot_time.get(symbol)
    if last_snap is None or (now - last_snap).total_seconds() >= _SNAPSHOT_INTERVAL:
        try:
            db.save_price_snapshot(symbol, price, now)
            engine.last_snapshot_time[symbol] = now
        except Exception:
            pass  # never crash the engine over a price snapshot

    # Run trigger detectors — pass trade_side/trade_size for CVD accumulation
    trade_side = getattr(update, "trade_side", None)
    trade_size = getattr(update, "trade_size", None)

    for setup_id, detector in list(engine.detectors.items()):
        if detector.symbol != symbol:
            continue

        result = detector.on_price_tick(price, now, trade_side, trade_size)

        if result.action == TriggerAction.NONE:
            continue

        setup = db.load_setup(setup_id)
        if setup is None:
            engine.detectors.pop(setup_id, None)
            continue

        if result.action == TriggerAction.CROSSED:
            updated = setup.model_copy(update={
                "wick_extreme": result.wick_extreme,
                "validity_candle": detector._cross_candle,
            })
            db.save_setup(updated)
            crossed = sm.transition(updated, SetupState.CROSSED,
                                    payload={"wick_extreme": result.wick_extreme, "price": price})
            waiting = sm.transition(
                db.load_setup(setup_id),  # type: ignore[arg-type]
                SetupState.WAITING_FOR_REENTRY,
                payload={"wick_extreme": result.wick_extreme},
            )
            notify_subscribers(engine, WSSetupUpdated(setup=waiting).model_dump(mode="json"))
            logger.info(
                "Setup %s CROSSED level=%.4f wick=%.4f",
                setup_id, setup.liquidity_level, result.wick_extreme or price,
            )

        elif result.action == TriggerAction.TRIGGER:
            engine.detectors.pop(setup_id, None)
            fresh = db.load_setup(setup_id)
            if fresh is None:
                continue
            if result.wick_extreme:
                fresh = fresh.model_copy(update={"wick_extreme": result.wick_extreme})
                db.save_setup(fresh)
            triggered = sm.transition(fresh, SetupState.TRIGGERED,
                                      payload={"price": price, "wick_extreme": result.wick_extreme})
            logger.info("Setup %s TRIGGERED @ %.4f (time_below=%.1fs cvd=%.4f)",
                        setup_id, price,
                        result.time_below_seconds or 0,
                        result.cvd_change or 0)
            notify_subscribers(engine, WSSetupUpdated(setup=triggered).model_dump(mode="json"))

            # Capture V4 trigger metrics in closure for execute_entry
            _time_below = result.time_below_seconds
            _cvd_change = result.cvd_change

            async def _run_entry(t: Setup, tb=_time_below, cvd=_cvd_change) -> None:
                async with engine.semaphore:
                    assert engine.order_mgr is not None
                    try:
                        final = await engine.order_mgr.execute_entry(
                            t,
                            time_below_seconds=tb,
                            cvd_change=cvd,
                        )
                        notify_subscribers(engine, WSSetupUpdated(setup=final).model_dump(mode="json"))
                    except Exception as exc:
                        logger.exception("execute_entry failed for setup %s: %s", t.id, exc)
                        fresh = db.load_setup(t.id)
                        if fresh and SetupState(fresh.state) == SetupState.PENDING_ENTRY:
                            errored = sm.transition(
                                fresh, SetupState.ERROR,
                                payload={"reason": "execute_entry_exception", "error": str(exc)},
                                source="engine",
                            )
                            notify_subscribers(engine, WSSetupUpdated(setup=errored).model_dump(mode="json"))

            asyncio.create_task(_run_entry(triggered), name=f"entry_{setup_id}")

        elif result.action == TriggerAction.EXPIRE:
            engine.detectors.pop(setup_id, None)
            fresh = db.load_setup(setup_id)
            if fresh:
                expired = sm.transition(fresh, SetupState.EXPIRED,
                                        payload={"reason": "validity_window_closed", "price": price})
                notify_subscribers(engine, WSSetupUpdated(setup=expired).model_dump(mode="json"))
            logger.info("Setup %s EXPIRED (window closed)", setup_id)


async def _handle_paper_fill(fill: dict, engine: EngineState) -> None:
    """Paper engine reported a fill — map it to TP or SL fill handler."""
    order_id = fill.get("order_id", "")
    if not order_id.startswith("PAPER-"):
        return

    assert engine.order_mgr is not None
    for setup in db.load_active_setups():
        state = SetupState(setup.state)
        if state not in (
            SetupState.OPEN, SetupState.TP1_HIT, SetupState.TP2_HIT,
            SetupState.STOP_PLACED, SetupState.TAKE_PROFITS_PLACED,
        ):
            continue

        if setup.hl_order_id_sl == order_id:
            async def _run_stop(s: Setup) -> None:
                async with engine.semaphore:
                    final = await engine.order_mgr.handle_stop_fill(s)
                    notify_subscribers(engine, WSSetupUpdated(setup=final).model_dump(mode="json"))
            asyncio.create_task(_run_stop(setup), name=f"stop_{setup.id}")
            return

        for i, tp_field in enumerate(("hl_order_id_tp1", "hl_order_id_tp2", "hl_order_id_tp3"), 1):
            if getattr(setup, tp_field) == order_id:
                tp_num = i

                async def _run_tp(s: Setup, n: int) -> None:
                    async with engine.semaphore:
                        final = await engine.order_mgr.handle_tp_fill(s, n)
                        notify_subscribers(engine, WSSetupUpdated(setup=final).model_dump(mode="json"))

                asyncio.create_task(_run_tp(setup, tp_num), name=f"tp{tp_num}_{setup.id}")
                return


# ---------------------------------------------------------------------------
# Heartbeat
# ---------------------------------------------------------------------------

async def _heartbeat_writer(engine: EngineState) -> None:
    _prune_every = 3600  # prune price_snapshots once per hour
    _ticks_until_prune = _prune_every // 5  # heartbeat fires every 5s

    ticks = 0
    while True:
        try:
            db.write_heartbeat()
            active_count = len(db.load_active_setups())
            notify_subscribers(engine, WSHeartbeat(
                ts=datetime.utcnow().isoformat(),
                paper_mode=settings.paper_mode,
                active_setups=active_count,
            ).model_dump())

            ticks += 1
            if ticks >= _ticks_until_prune:
                ticks = 0
                deleted = db.prune_price_snapshots(days=7)
                if deleted:
                    logger.info("Pruned %d old price_snapshots (>7 days)", deleted)
        except Exception:
            pass
        await asyncio.sleep(5)
