from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from typing import Optional

from core.config import settings
from core.models import (
    AuditEvent,
    Setup,
    SetupState,
    ACTIVE_STATES,
    TERMINAL_STATES,
    HandpickedSweep,
    SweepOutcome,
)

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None

# Current schema version — increment when adding migrations
_SCHEMA_VERSION = 5

# Resolve database path: if relative, anchor it to this file's directory so
# the DB is always found regardless of the working directory uvicorn was
# launched from.
def _resolve_db_path() -> str:
    path = settings.database_path
    if not os.path.isabs(path):
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(base, path)
    return path


_DB_PATH = _resolve_db_path()


def _get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(
            _DB_PATH,
            check_same_thread=False,
            detect_types=sqlite3.PARSE_DECLTYPES,
            timeout=15,
        )
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        # Checkpoint WAL every 1000 pages — prevents unbounded WAL growth
        _conn.execute("PRAGMA wal_autocheckpoint=1000")
        _conn.commit()
    return _conn


def close_db() -> None:
    """Called on shutdown to flush WAL and close cleanly."""
    global _conn
    if _conn is not None:
        try:
            _conn.execute("PRAGMA optimize")
            _conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            _conn.close()
        except Exception:
            pass
        _conn = None


# ---------------------------------------------------------------------------
# Schema (version 1 — initial)
# ---------------------------------------------------------------------------

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS setups (
    id                  TEXT PRIMARY KEY,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    symbol              TEXT NOT NULL,
    side                TEXT NOT NULL,
    liquidity_level     REAL NOT NULL,
    dollar_risk         REAL NOT NULL,
    state               TEXT NOT NULL,
    wick_extreme        REAL,
    validity_candle     TEXT,
    entry_price_actual  REAL,
    stop_price          REAL,
    position_size       REAL,
    tp1_price           REAL,
    tp2_price           REAL,
    tp3_price           REAL,
    tp1_size            REAL,
    tp2_size            REAL,
    tp3_size            REAL,
    tp1_hit             INTEGER NOT NULL DEFAULT 0,
    tp2_hit             INTEGER NOT NULL DEFAULT 0,
    tp3_hit             INTEGER NOT NULL DEFAULT 0,
    hl_order_id_entry   TEXT,
    hl_order_id_sl      TEXT,
    hl_order_id_tp1     TEXT,
    hl_order_id_tp2     TEXT,
    hl_order_id_tp3     TEXT,
    realized_pnl        REAL,
    armed_at            TEXT,
    triggered_at        TEXT,
    filled_at           TEXT,
    closed_at           TEXT,
    paper_mode          INTEGER NOT NULL DEFAULT 1,
    error_message       TEXT,
    meta                TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,
    setup_id    TEXT,
    event_type  TEXT NOT NULL,
    from_state  TEXT,
    to_state    TEXT,
    payload     TEXT,
    source      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS system_state (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_setups_state      ON setups(state);
CREATE INDEX IF NOT EXISTS idx_setups_symbol     ON setups(symbol);
CREATE INDEX IF NOT EXISTS idx_audit_setup_id    ON audit_log(setup_id);
CREATE INDEX IF NOT EXISTS idx_audit_timestamp   ON audit_log(timestamp);
"""

# ---------------------------------------------------------------------------
# Migration to version 2: add price_snapshots table
# ---------------------------------------------------------------------------

_MIGRATION_V2 = """
CREATE TABLE IF NOT EXISTS price_snapshots (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    symbol    TEXT NOT NULL,
    price     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_snapshots_symbol_ts ON price_snapshots(symbol, timestamp);
"""

# ---------------------------------------------------------------------------
# Migration to version 4: add v4_metrics and chart_snapshot columns
# ---------------------------------------------------------------------------

_MIGRATION_V4_COLUMNS = [
    "ALTER TABLE setups ADD COLUMN v4_metrics     TEXT",
    "ALTER TABLE setups ADD COLUMN chart_snapshot TEXT",
]

# ---------------------------------------------------------------------------
# Migration to version 5: add handpicked_sweeps table
# ---------------------------------------------------------------------------

_MIGRATION_V5_SWEEPS = """
CREATE TABLE IF NOT EXISTS handpicked_sweeps (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timestamp_start TEXT NOT NULL,
    timestamp_end TEXT NOT NULL,
    liquidity_level REAL NOT NULL,
    outcome_tag TEXT NOT NULL,
    session_tag TEXT,
    meta TEXT
);
CREATE INDEX IF NOT EXISTS idx_sweeps_symbol ON handpicked_sweeps(symbol);
"""


def initialize_db() -> None:
    conn = _get_conn()
    with _lock:
        conn.executescript(_SCHEMA_V1)

        # Determine current version
        version_row = conn.execute("SELECT version FROM schema_version").fetchone()
        current_version = version_row["version"] if version_row else 0

        if current_version < 1:
            conn.execute("INSERT OR REPLACE INTO schema_version VALUES (1)")

        if current_version < 2:
            conn.executescript(_MIGRATION_V2)
            conn.execute("UPDATE schema_version SET version=2")

        if current_version < 4:
            # ALTER TABLE does not support IF NOT EXISTS; check columns first
            existing = {
                row[1]
                for row in conn.execute("PRAGMA table_info(setups)").fetchall()
            }
            for stmt in _MIGRATION_V4_COLUMNS:
                col = stmt.split()[-2]  # last two words: <colname> <type>
                if col not in existing:
                    conn.execute(stmt)
            conn.execute("INSERT OR REPLACE INTO schema_version VALUES (4)")

        if current_version < 5:
            conn.executescript(_MIGRATION_V5_SWEEPS)
            conn.execute("INSERT OR REPLACE INTO schema_version VALUES (5)")

        conn.commit()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _dt(val: Optional[str]) -> Optional[datetime]:
    if val is None:
        return None
    return datetime.fromisoformat(val)


def _row_to_setup(row: sqlite3.Row) -> Setup:
    d = dict(row)
    for field in ("created_at", "updated_at", "validity_candle",
                  "armed_at", "triggered_at", "filled_at", "closed_at"):
        d[field] = _dt(d.get(field))
    d["tp1_hit"] = bool(d.get("tp1_hit", 0))
    d["tp2_hit"] = bool(d.get("tp2_hit", 0))
    d["tp3_hit"] = bool(d.get("tp3_hit", 0))
    d["paper_mode"] = bool(d.get("paper_mode", 1))
    meta_raw = d.get("meta")
    d["meta"] = json.loads(meta_raw) if meta_raw else None
    v4m_raw = d.get("v4_metrics")
    d["v4_metrics"] = json.loads(v4m_raw) if v4m_raw else None
    snap_raw = d.get("chart_snapshot")
    d["chart_snapshot"] = json.loads(snap_raw) if snap_raw else None
    return Setup(**d)


def _setup_to_params(s: Setup) -> dict:
    def fmt(val):
        if isinstance(val, datetime):
            return val.isoformat()
        return val

    return {
        "id": s.id,
        "created_at": fmt(s.created_at),
        "updated_at": fmt(s.updated_at),
        "symbol": s.symbol,
        "side": s.side if isinstance(s.side, str) else s.side.value,
        "liquidity_level": s.liquidity_level,
        "dollar_risk": s.dollar_risk,
        "state": s.state if isinstance(s.state, str) else s.state.value,
        "wick_extreme": s.wick_extreme,
        "validity_candle": fmt(s.validity_candle),
        "entry_price_actual": s.entry_price_actual,
        "stop_price": s.stop_price,
        "position_size": s.position_size,
        "tp1_price": s.tp1_price,
        "tp2_price": s.tp2_price,
        "tp3_price": s.tp3_price,
        "tp1_size": s.tp1_size,
        "tp2_size": s.tp2_size,
        "tp3_size": s.tp3_size,
        "tp1_hit": int(s.tp1_hit),
        "tp2_hit": int(s.tp2_hit),
        "tp3_hit": int(s.tp3_hit),
        "hl_order_id_entry": s.hl_order_id_entry,
        "hl_order_id_sl": s.hl_order_id_sl,
        "hl_order_id_tp1": s.hl_order_id_tp1,
        "hl_order_id_tp2": s.hl_order_id_tp2,
        "hl_order_id_tp3": s.hl_order_id_tp3,
        "realized_pnl": s.realized_pnl,
        "armed_at": fmt(s.armed_at),
        "triggered_at": fmt(s.triggered_at),
        "filled_at": fmt(s.filled_at),
        "closed_at": fmt(s.closed_at),
        "paper_mode": int(s.paper_mode),
        "error_message": s.error_message,
        "meta": json.dumps(s.meta) if s.meta else None,
        "v4_metrics": json.dumps(s.v4_metrics) if s.v4_metrics else None,
        "chart_snapshot": json.dumps(s.chart_snapshot) if s.chart_snapshot else None,
    }


# ---------------------------------------------------------------------------
# Setup CRUD
# ---------------------------------------------------------------------------

_UPSERT_SETUP = """
INSERT INTO setups (
    id, created_at, updated_at, symbol, side, liquidity_level, dollar_risk,
    state, wick_extreme, validity_candle, entry_price_actual, stop_price,
    position_size, tp1_price, tp2_price, tp3_price,
    tp1_size, tp2_size, tp3_size,
    tp1_hit, tp2_hit, tp3_hit,
    hl_order_id_entry, hl_order_id_sl,
    hl_order_id_tp1, hl_order_id_tp2, hl_order_id_tp3,
    realized_pnl, armed_at, triggered_at, filled_at, closed_at,
    paper_mode, error_message, meta, v4_metrics, chart_snapshot
) VALUES (
    :id, :created_at, :updated_at, :symbol, :side, :liquidity_level, :dollar_risk,
    :state, :wick_extreme, :validity_candle, :entry_price_actual, :stop_price,
    :position_size, :tp1_price, :tp2_price, :tp3_price,
    :tp1_size, :tp2_size, :tp3_size,
    :tp1_hit, :tp2_hit, :tp3_hit,
    :hl_order_id_entry, :hl_order_id_sl,
    :hl_order_id_tp1, :hl_order_id_tp2, :hl_order_id_tp3,
    :realized_pnl, :armed_at, :triggered_at, :filled_at, :closed_at,
    :paper_mode, :error_message, :meta, :v4_metrics, :chart_snapshot
)
ON CONFLICT(id) DO UPDATE SET
    updated_at=excluded.updated_at, state=excluded.state,
    wick_extreme=excluded.wick_extreme, validity_candle=excluded.validity_candle,
    entry_price_actual=excluded.entry_price_actual, stop_price=excluded.stop_price,
    position_size=excluded.position_size,
    tp1_price=excluded.tp1_price, tp2_price=excluded.tp2_price, tp3_price=excluded.tp3_price,
    tp1_size=excluded.tp1_size, tp2_size=excluded.tp2_size, tp3_size=excluded.tp3_size,
    tp1_hit=excluded.tp1_hit, tp2_hit=excluded.tp2_hit, tp3_hit=excluded.tp3_hit,
    hl_order_id_entry=excluded.hl_order_id_entry, hl_order_id_sl=excluded.hl_order_id_sl,
    hl_order_id_tp1=excluded.hl_order_id_tp1, hl_order_id_tp2=excluded.hl_order_id_tp2,
    hl_order_id_tp3=excluded.hl_order_id_tp3,
    realized_pnl=excluded.realized_pnl,
    armed_at=excluded.armed_at, triggered_at=excluded.triggered_at,
    filled_at=excluded.filled_at, closed_at=excluded.closed_at,
    error_message=excluded.error_message, meta=excluded.meta,
    v4_metrics=excluded.v4_metrics, chart_snapshot=excluded.chart_snapshot
"""

_INSERT_AUDIT = """
INSERT INTO audit_log (timestamp, setup_id, event_type, from_state, to_state, payload, source)
VALUES (:timestamp, :setup_id, :event_type, :from_state, :to_state, :payload, :source)
"""


def save_setup(setup: Setup) -> None:
    conn = _get_conn()
    with _lock:
        conn.execute(_UPSERT_SETUP, _setup_to_params(setup))
        conn.commit()


def save_setup_and_audit(setup: Setup, event: AuditEvent) -> None:
    """Atomic: upsert setup row + append audit event in a single transaction."""
    conn = _get_conn()
    audit_params = {
        "timestamp": event.timestamp.isoformat(),
        "setup_id": event.setup_id,
        "event_type": event.event_type,
        "from_state": event.from_state,
        "to_state": event.to_state,
        "payload": json.dumps(event.payload) if event.payload else None,
        "source": event.source,
    }
    with _lock:
        conn.execute(_UPSERT_SETUP, _setup_to_params(setup))
        conn.execute(_INSERT_AUDIT, audit_params)
        conn.commit()


def load_setup(setup_id: str) -> Optional[Setup]:
    conn = _get_conn()
    row = conn.execute("SELECT * FROM setups WHERE id=?", (setup_id,)).fetchone()
    return _row_to_setup(row) if row else None


def load_active_setups() -> list[Setup]:
    placeholders = ",".join("?" * len(ACTIVE_STATES))
    state_values = [s.value for s in ACTIVE_STATES]
    conn = _get_conn()
    rows = conn.execute(
        f"SELECT * FROM setups WHERE state IN ({placeholders}) ORDER BY created_at",
        state_values,
    ).fetchall()
    return [_row_to_setup(r) for r in rows]


def load_all_setups(limit: int = 100, offset: int = 0) -> list[Setup]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM setups ORDER BY created_at DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    return [_row_to_setup(r) for r in rows]


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

def append_audit_event(event: AuditEvent) -> None:
    conn = _get_conn()
    params = {
        "timestamp": event.timestamp.isoformat(),
        "setup_id": event.setup_id,
        "event_type": event.event_type,
        "from_state": event.from_state,
        "to_state": event.to_state,
        "payload": json.dumps(event.payload) if event.payload else None,
        "source": event.source,
    }
    with _lock:
        conn.execute(_INSERT_AUDIT, params)
        conn.commit()


def load_audit_log(setup_id: Optional[str] = None, limit: int = 200) -> list[AuditEvent]:
    conn = _get_conn()
    if setup_id:
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE setup_id=? ORDER BY timestamp DESC LIMIT ?",
            (setup_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM audit_log ORDER BY timestamp DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        AuditEvent(
            timestamp=datetime.fromisoformat(r["timestamp"]),
            setup_id=r["setup_id"],
            event_type=r["event_type"],
            from_state=r["from_state"],
            to_state=r["to_state"],
            payload=json.loads(r["payload"]) if r["payload"] else None,
            source=r["source"],
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# System state (heartbeat)
# ---------------------------------------------------------------------------

def write_heartbeat() -> None:
    conn = _get_conn()
    with _lock:
        conn.execute(
            "INSERT OR REPLACE INTO system_state (key, value) VALUES ('last_heartbeat', ?)",
            (datetime.utcnow().isoformat(),),
        )
        conn.commit()


def read_heartbeat() -> Optional[datetime]:
    conn = _get_conn()
    row = conn.execute(
        "SELECT value FROM system_state WHERE key='last_heartbeat'"
    ).fetchone()
    return datetime.fromisoformat(row["value"]) if row else None


# ---------------------------------------------------------------------------
# Price snapshots — dedicated table (not mixed into audit_log)
# ---------------------------------------------------------------------------

def save_price_snapshot(symbol: str, price: float, timestamp: datetime) -> None:
    conn = _get_conn()
    with _lock:
        conn.execute(
            "INSERT INTO price_snapshots (timestamp, symbol, price) VALUES (?, ?, ?)",
            (timestamp.isoformat(), symbol, price),
        )
        conn.commit()


def load_price_history(
    symbol: str, from_ts: datetime, to_ts: datetime
) -> list[tuple[datetime, float]]:
    """Return (timestamp, price) pairs for a symbol within a time window."""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT timestamp, price FROM price_snapshots "
        "WHERE symbol=? AND timestamp >= ? AND timestamp <= ? "
        "ORDER BY timestamp ASC",
        (symbol, from_ts.isoformat(), to_ts.isoformat()),
    ).fetchall()
    return [(datetime.fromisoformat(r["timestamp"]), r["price"]) for r in rows]


def get_latest_price(symbol: str) -> Optional[tuple[float, datetime]]:
    conn = _get_conn()
    row = conn.execute(
        "SELECT price, timestamp FROM price_snapshots "
        "WHERE symbol=? ORDER BY timestamp DESC LIMIT 1",
        (symbol,),
    ).fetchone()
    if not row:
        return None
    return row["price"], datetime.fromisoformat(row["timestamp"])


def prune_price_snapshots(days: int = 7) -> int:
    """
    Delete price_snapshots older than `days` days.

    Called periodically from the heartbeat loop to prevent unbounded table growth.
    At 1 write/sec per symbol, 7 days of BTC data ≈ 604,800 rows — manageable,
    but without pruning it compounds indefinitely.

    Returns the number of rows deleted.
    """
    cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
    conn = _get_conn()
    with _lock:
        cursor = conn.execute(
            "DELETE FROM price_snapshots WHERE timestamp < ?",
            (cutoff,),
        )
        conn.commit()
    return cursor.rowcount


# ---------------------------------------------------------------------------
# Handpicked Sweeps (Research Lab)
# ---------------------------------------------------------------------------

def save_handpicked_sweep(sweep: HandpickedSweep) -> None:
    conn = _get_conn()
    params = {
        "id": sweep.id,
        "created_at": sweep.created_at.isoformat(),
        "symbol": sweep.symbol,
        "timestamp_start": sweep.timestamp_start.isoformat(),
        "timestamp_end": sweep.timestamp_end.isoformat(),
        "liquidity_level": sweep.liquidity_level,
        "outcome_tag": sweep.outcome_tag.value,
        "session_tag": sweep.session_tag,
        "meta": json.dumps(sweep.meta) if sweep.meta else None,
    }
    stmt = """
    INSERT INTO handpicked_sweeps (
        id, created_at, symbol, timestamp_start, timestamp_end,
        liquidity_level, outcome_tag, session_tag, meta
    ) VALUES (
        :id, :created_at, :symbol, :timestamp_start, :timestamp_end,
        :liquidity_level, :outcome_tag, :session_tag, :meta
    )
    ON CONFLICT(id) DO UPDATE SET
        timestamp_start=excluded.timestamp_start,
        timestamp_end=excluded.timestamp_end,
        liquidity_level=excluded.liquidity_level,
        outcome_tag=excluded.outcome_tag,
        session_tag=excluded.session_tag,
        meta=excluded.meta
    """
    with _lock:
        conn.execute(stmt, params)
        conn.commit()


def _row_to_handpicked_sweep(row: sqlite3.Row) -> HandpickedSweep:
    d = dict(row)
    d["created_at"] = datetime.fromisoformat(d["created_at"])
    d["timestamp_start"] = datetime.fromisoformat(d["timestamp_start"])
    d["timestamp_end"] = datetime.fromisoformat(d["timestamp_end"])
    d["outcome_tag"] = SweepOutcome(d["outcome_tag"])
    meta_raw = d.get("meta")
    d["meta"] = json.loads(meta_raw) if meta_raw else None
    return HandpickedSweep(**d)


def load_all_handpicked_sweeps() -> list[HandpickedSweep]:
    conn = _get_conn()
    rows = conn.execute("SELECT * FROM handpicked_sweeps ORDER BY created_at DESC").fetchall()
    return [_row_to_handpicked_sweep(r) for r in rows]


def delete_handpicked_sweep(sweep_id: str) -> None:
    conn = _get_conn()
    with _lock:
        conn.execute("DELETE FROM handpicked_sweeps WHERE id=?", (sweep_id,))
        conn.commit()


def patch_handpicked_sweep_meta(sweep_id: str, meta: dict) -> None:
    conn = _get_conn()
    with _lock:
        conn.execute(
            "UPDATE handpicked_sweeps SET meta=? WHERE id=?",
            (json.dumps(meta), sweep_id),
        )
        conn.commit()
