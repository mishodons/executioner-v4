from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

import core.database as db
import core.state_machine as sm
from core.models import AuditEvent, SetupState, Setup
from hyperliquid.client import HyperliquidClient

logger = logging.getLogger(__name__)


@dataclass
class ReconciliationReport:
    anomalies: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)

    def log(self) -> None:
        if self.anomalies:
            for a in self.anomalies:
                logger.warning("RECONCILE anomaly: %s", a)
        if self.actions:
            for a in self.actions:
                logger.info("RECONCILE action: %s", a)
        if not self.anomalies and not self.actions:
            logger.info("RECONCILE: clean — no anomalies found")


async def reconcile(client: HyperliquidClient) -> ReconciliationReport:
    """
    Run once at engine startup before the WebSocket feed connects.

    Checks live Hyperliquid state against local DB and repairs any gaps.
    """
    report = ReconciliationReport()
    active = db.load_active_setups()

    if not active:
        logger.info("RECONCILE: no active setups to check")
        return report

    for setup in active:
        try:
            await _reconcile_setup(setup, client, report)
        except Exception as exc:
            logger.exception("RECONCILE error for setup %s: %s", setup.id, exc)
            report.anomalies.append(f"Setup {setup.id}: exception during reconcile — {exc}")

    report.log()
    return report


async def _reconcile_setup(
    setup: Setup,
    client: HyperliquidClient,
    report: ReconciliationReport,
) -> None:
    state = SetupState(setup.state)

    # States that are just watching for market events — nothing on exchange
    if state in (SetupState.ARMED, SetupState.CROSSED, SetupState.WAITING_FOR_REENTRY):
        report.actions.append(
            f"Setup {setup.id} ({setup.symbol} {setup.state}): resuming market monitoring"
        )
        return

    # PENDING_ENTRY — check if fill happened while app was down
    if state == SetupState.PENDING_ENTRY:
        if not setup.hl_order_id_entry:
            # Order was never placed (engine crashed between PENDING_ENTRY write and order placement).
            # Transition to ERROR so the setup is no longer stuck.
            sm.transition(setup, SetupState.ERROR,
                          payload={"reconciled": True, "reason": "pending_entry_no_order_id"},
                          source="reconciler")
            report.anomalies.append(
                f"Setup {setup.id}: stuck in PENDING_ENTRY with no entry order ID "
                f"(engine likely restarted mid-entry) — transitioned to ERROR"
            )
            return

        open_orders = await client.get_open_orders(setup.symbol)
        open_ids = {str(o.get("oid")) for o in open_orders}

        if setup.hl_order_id_entry not in open_ids:
            position = await client.get_position(setup.symbol)
            if position and abs(float(position.get("szi", 0))) > 0:
                entry_price = float(position.get("entryPx", 0))
                updated = setup.model_copy(update={"entry_price_actual": entry_price})
                db.save_setup(updated)
                sm.transition(updated, SetupState.FILLED,
                              payload={"reconciled": True, "entry_price": entry_price},
                              source="reconciler")
                report.actions.append(
                    f"Setup {setup.id}: was PENDING_ENTRY, found filled position "
                    f"at {entry_price} — transitioned to FILLED"
                )
            else:
                sm.transition(setup, SetupState.REJECTED,
                              payload={"reconciled": True, "reason": "order_gone_no_position"},
                              source="reconciler")
                report.anomalies.append(
                    f"Setup {setup.id}: entry order gone with no position — transitioned to REJECTED"
                )
        return

    # OPEN / TP_HIT states — verify position + orders still exist
    if state in (
        SetupState.OPEN,
        SetupState.TP1_HIT,
        SetupState.TP2_HIT,
        SetupState.TP3_HIT,
        SetupState.STOP_PLACED,
        SetupState.TAKE_PROFITS_PLACED,
    ):
        position = await client.get_position(setup.symbol)
        live_size = abs(float(position.get("szi", 0))) if position else 0.0

        if live_size == 0:
            sm.transition(setup, SetupState.STOPPED,
                          payload={"reconciled": True, "reason": "position_gone_on_startup"},
                          source="reconciler")
            report.anomalies.append(
                f"Setup {setup.id}: was {state.value}, position gone on startup — transitioned to STOPPED"
            )
            return

        open_orders = await client.get_open_orders(setup.symbol)
        open_ids = {str(o.get("oid")) for o in open_orders}

        sl_missing = (
            setup.hl_order_id_sl is not None
            and setup.hl_order_id_sl not in open_ids
        )

        if sl_missing and setup.stop_price and setup.position_size:
            logger.critical(
                "Setup %s: SL order missing! Re-placing stop at %s",
                setup.id, setup.stop_price,
            )
            try:
                from core.models import TradeSide
                sl_side = TradeSide.LONG if setup.side == "short" else TradeSide.SHORT
                remaining_size = live_size
                result = await client.place_limit_order(
                    symbol=setup.symbol,
                    side=sl_side,
                    size=remaining_size,
                    price=setup.stop_price,
                    reduce_only=True,
                )
                updated = setup.model_copy(update={"hl_order_id_sl": result["order_id"]})
                db.save_setup(updated)
                db.append_audit_event(AuditEvent(
                    setup_id=setup.id,
                    event_type="order_placed",
                    payload={"type": "stop_loss_replaced", "order_id": result["order_id"]},
                    source="reconciler",
                ))
                report.actions.append(
                    f"Setup {setup.id}: re-placed missing SL order → {result['order_id']}"
                )
            except Exception as exc:
                report.anomalies.append(
                    f"Setup {setup.id}: FAILED to re-place SL order — {exc}"
                )

        report.actions.append(
            f"Setup {setup.id} ({setup.symbol} {state.value}): position intact (size={live_size}), resuming"
        )
