// ---------------------------------------------------------------------------
// Domain types — mirror Python models
// ---------------------------------------------------------------------------

export type SetupState =
  | 'draft' | 'armed' | 'crossed' | 'waiting_for_reentry'
  | 'triggered' | 'pending_entry' | 'filled' | 'partially_filled'
  | 'stop_placed' | 'take_profits_placed' | 'open'
  | 'tp1_hit' | 'tp2_hit' | 'tp3_hit'
  | 'stopped' | 'cancelled' | 'expired' | 'rejected' | 'error'

export type TradeSide = 'long' | 'short'

export interface Setup {
  id: string
  created_at: string
  updated_at: string
  symbol: string
  side: TradeSide
  liquidity_level: number
  dollar_risk: number
  state: SetupState
  wick_extreme: number | null
  validity_candle: string | null
  entry_price_actual: number | null
  stop_price: number | null
  position_size: number | null
  tp1_price: number | null
  tp2_price: number | null
  tp3_price: number | null
  tp1_size: number | null
  tp2_size: number | null
  tp3_size: number | null
  tp1_hit: boolean
  tp2_hit: boolean
  tp3_hit: boolean
  hl_order_id_entry: string | null
  hl_order_id_sl: string | null
  hl_order_id_tp1: string | null
  hl_order_id_tp2: string | null
  hl_order_id_tp3: string | null
  realized_pnl: number | null
  armed_at: string | null
  triggered_at: string | null
  filled_at: string | null
  closed_at: string | null
  paper_mode: boolean
  error_message: string | null
  r_multiple: number | null
  // V4 analytics
  v4_metrics: V4Metrics | null
  chart_snapshot: OHLCVCandle[] | null
}

export interface V4Metrics {
  wick_to_body_ratio: number | null
  volume_spike: number | null
  cvd_divergence: number | null
  time_below_seconds: number | null
  conviction: 'HIGH' | 'LOW'
  mfe: number | null
  mae: number | null
}

export interface OHLCVCandle {
  t: number   // open time ms
  o: number
  h: number
  l: number
  c: number
  v: number
}

// ---------------------------------------------------------------------------
// WebSocket event types
// ---------------------------------------------------------------------------

export interface WSPriceTick {
  type: 'price_tick'
  symbol: string
  price: number
  timestamp: string
}

export interface WSSetupUpdated {
  type: 'setup_updated'
  setup: Setup
}

export interface WSHeartbeat {
  type: 'heartbeat'
  ts: string
  paper_mode: boolean
  active_setups: number
}

export interface WSEngineStatus {
  type: 'engine_status'
  running: boolean
  message: string
}

export type WSEvent = WSPriceTick | WSSetupUpdated | WSHeartbeat | WSEngineStatus

// ---------------------------------------------------------------------------
// UI helpers
// ---------------------------------------------------------------------------

export const ACTIVE_STATES: Set<SetupState> = new Set([
  'armed', 'crossed', 'waiting_for_reentry', 'triggered',
  'pending_entry', 'filled', 'partially_filled',
  'stop_placed', 'take_profits_placed', 'open',
  'tp1_hit', 'tp2_hit', 'tp3_hit',
])

export const TERMINAL_STATES: Set<SetupState> = new Set([
  'stopped', 'cancelled', 'expired', 'rejected', 'error',
])

export function stateColor(state: SetupState): string {
  switch (state) {
    case 'armed': return 'text-blue-400 bg-blue-400/10'
    case 'crossed':
    case 'waiting_for_reentry': return 'text-yellow-400 bg-yellow-400/10'
    case 'triggered':
    case 'pending_entry': return 'text-orange-400 bg-orange-400/10'
    case 'filled':
    case 'stop_placed':
    case 'take_profits_placed':
    case 'open': return 'text-green-400 bg-green-400/10'
    case 'tp1_hit': return 'text-emerald-400 bg-emerald-400/10'
    case 'tp2_hit': return 'text-emerald-300 bg-emerald-300/10'
    case 'tp3_hit': return 'text-emerald-200 bg-emerald-200/10'
    case 'stopped': return 'text-red-400 bg-red-400/10'
    case 'cancelled': return 'text-gray-400 bg-gray-400/10'
    case 'expired': return 'text-gray-500 bg-gray-500/10'
    case 'error': return 'text-red-500 bg-red-500/10'
    default: return 'text-gray-400 bg-gray-400/10'
  }
}

export function fmt(n: number | null, decimals = 2): string {
  if (n === null) return '—'
  return n.toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })
}

export function fmtTs(iso: string | null): string {
  if (!iso) return '—'
  return new Date(iso).toLocaleTimeString('en-US', { hour12: false })
}
