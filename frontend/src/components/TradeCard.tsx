import { useState } from 'react'
import type { Setup, V4Metrics } from '../lib/types'
import { stateColor, fmt, fmtTs } from '../lib/types'
import { MiniChart } from './MiniChart'

interface TradeCardProps {
  setup: Setup
}

function dur(a: string | null, b: string | null): string {
  if (!a || !b) return '—'
  const ms = new Date(b).getTime() - new Date(a).getTime()
  if (ms < 0) return '—'
  if (ms < 60_000) return `${Math.round(ms / 1000)}s`
  return `${Math.round(ms / 60_000)}m`
}

function MetricRow({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="flex flex-col">
      <span className="text-gray-500 text-xs">{label}</span>
      <span className="text-white text-sm font-mono font-semibold">{value}</span>
      {sub && <span className="text-gray-600 text-xs">{sub}</span>}
    </div>
  )
}

function ConvictionBadge({ conviction }: { conviction: 'HIGH' | 'LOW' }) {
  return (
    <span className={`px-2 py-0.5 rounded text-xs font-bold uppercase tracking-wide ${
      conviction === 'HIGH'
        ? 'bg-emerald-500/20 text-emerald-400 border border-emerald-500/30'
        : 'bg-gray-700/50 text-gray-400 border border-gray-600/30'
    }`}>
      {conviction}
    </span>
  )
}

function Timeline({ setup }: { setup: Setup }) {
  const phases: { label: string; from: string | null; to: string | null; color: string }[] = [
    { label: 'Armed→Triggered', from: setup.armed_at, to: setup.triggered_at, color: 'bg-blue-500' },
    { label: 'Triggered→Filled', from: setup.triggered_at, to: setup.filled_at, color: 'bg-orange-500' },
    { label: 'Filled→Closed', from: setup.filled_at, to: setup.closed_at, color: 'bg-purple-500' },
  ].filter(p => p.from && p.to)

  if (phases.length === 0) return null

  return (
    <div className="mt-3">
      <div className="text-xs text-gray-500 mb-1 uppercase tracking-wider">Timeline</div>
      <div className="flex gap-1 items-center">
        {phases.map((p, i) => (
          <div key={i} className="flex items-center gap-1 min-w-0">
            <div className={`h-1.5 rounded-full flex-1 min-w-[24px] ${p.color}`} />
            <span className="text-gray-500 text-xs whitespace-nowrap">{p.label} <span className="text-gray-400">{dur(p.from, p.to)}</span></span>
            {i < phases.length - 1 && <span className="text-gray-700">→</span>}
          </div>
        ))}
      </div>
    </div>
  )
}

function MetricsPane({ m }: { m: V4Metrics }) {
  const rows = [
    {
      label: 'Conviction',
      value: <ConvictionBadge conviction={m.conviction} />,
    },
    {
      label: 'Time Below Level',
      value: m.time_below_seconds != null ? `${m.time_below_seconds.toFixed(1)}s` : '—',
    },
    {
      label: 'Wick / Body Ratio',
      value: m.wick_to_body_ratio != null ? `${m.wick_to_body_ratio.toFixed(2)}×` : '—',
    },
    {
      label: 'Volume Spike',
      value: m.volume_spike != null ? `${m.volume_spike.toFixed(2)}×` : '—',
    },
    {
      label: 'CVD Divergence',
      value: m.cvd_divergence != null
        ? (m.cvd_divergence > 0 ? `+${m.cvd_divergence.toFixed(4)}` : m.cvd_divergence.toFixed(4))
        : '—',
      sub: m.cvd_divergence != null
        ? (m.cvd_divergence > 0 ? 'Net buying (absorption)' : 'Net selling (no absorption)')
        : undefined,
    },
    {
      label: 'MFE',
      value: m.mfe != null ? `${m.mfe >= 0 ? '+' : ''}${m.mfe.toFixed(4)}` : '—',
      sub: 'Max Favorable Excursion',
    },
    {
      label: 'MAE',
      value: m.mae != null ? `${m.mae >= 0 ? '+' : ''}${m.mae.toFixed(4)}` : '—',
      sub: 'Max Adverse Excursion',
    },
  ]

  return (
    <div className="mt-3 grid grid-cols-2 gap-x-6 gap-y-3 sm:grid-cols-3">
      {rows.map(r => (
        <div key={r.label} className="flex flex-col gap-0.5">
          <span className="text-gray-500 text-xs uppercase tracking-wider">{r.label}</span>
          <div className="text-white text-sm font-mono font-semibold">
            {typeof r.value === 'string' ? r.value : r.value}
          </div>
          {r.sub && <span className="text-gray-600 text-xs">{r.sub}</span>}
        </div>
      ))}
    </div>
  )
}

export function TradeCard({ setup }: TradeCardProps) {
  const [expanded, setExpanded] = useState(false)

  const pnl = setup.realized_pnl
  const rMult = setup.r_multiple
  const pnlStr = pnl != null
    ? `${pnl >= 0 ? '+' : ''}$${fmt(pnl, 2)}`
    : '—'
  const rStr = rMult != null
    ? `${rMult >= 0 ? '+' : ''}${rMult.toFixed(2)}R`
    : ''

  const sideColor = setup.side === 'long' ? 'text-green-400' : 'text-red-400'
  const pnlColor = pnl == null ? 'text-gray-500' : pnl >= 0 ? 'text-green-400' : 'text-red-400'

  return (
    <div className="bg-gray-900 border border-gray-800 rounded-lg overflow-hidden">
      {/* Summary row (always visible) */}
      <button
        onClick={() => setExpanded(e => !e)}
        className="w-full flex items-center gap-4 px-4 py-3 hover:bg-gray-800/50 transition-colors text-left"
      >
        {/* Symbol + side */}
        <div className="min-w-[90px]">
          <span className="text-white font-semibold text-sm">{setup.symbol}</span>
          <span className={`ml-2 text-xs font-bold uppercase ${sideColor}`}>{setup.side}</span>
        </div>

        {/* State badge */}
        <span className={`px-1.5 py-0.5 rounded text-xs uppercase font-medium ${stateColor(setup.state)}`}>
          {setup.state.replace(/_/g, ' ')}
        </span>

        {/* PnL */}
        <div className={`ml-auto font-mono font-semibold text-sm ${pnlColor}`}>
          {pnlStr}
          {rStr && <span className="ml-2 text-xs opacity-70">{rStr}</span>}
        </div>

        {/* Conviction badge (if available) */}
        {setup.v4_metrics && (
          <ConvictionBadge conviction={setup.v4_metrics.conviction} />
        )}

        {/* Timestamps */}
        <div className="text-gray-600 text-xs ml-2 hidden sm:block">
          {fmtTs(setup.armed_at)}
          {setup.closed_at && <> → {fmtTs(setup.closed_at)}</>}
        </div>

        {/* Expand chevron */}
        <span className={`text-gray-500 text-xs ml-2 transition-transform ${expanded ? 'rotate-180' : ''}`}>
          ▼
        </span>
      </button>

      {/* Expanded content */}
      {expanded && (
        <div className="border-t border-gray-800 px-4 pb-4 pt-3 space-y-4">
          {/* Mini chart */}
          <div>
            <div className="text-xs text-gray-500 uppercase tracking-wider mb-2">Chart Snapshot</div>
            <MiniChart candles={setup.chart_snapshot ?? []} setup={setup} />
          </div>

          {/* Price levels summary */}
          <div className="grid grid-cols-3 gap-3 text-xs font-mono">
            {[
              { l: 'Level', v: setup.liquidity_level, c: 'text-yellow-400' },
              { l: 'Entry', v: setup.entry_price_actual, c: 'text-blue-400' },
              { l: 'Stop', v: setup.stop_price, c: 'text-red-400' },
              { l: 'TP1', v: setup.tp1_price, c: 'text-emerald-400' },
              { l: 'TP2', v: setup.tp2_price, c: 'text-emerald-300' },
              { l: 'TP3', v: setup.tp3_price, c: 'text-emerald-200' },
            ].map(item => (
              <div key={item.l}>
                <span className="text-gray-600">{item.l}: </span>
                <span className={item.c}>{item.v != null ? fmt(item.v, 4) : '—'}</span>
              </div>
            ))}
          </div>

          {/* Timeline */}
          <Timeline setup={setup} />

          {/* V4 Metrics pane */}
          {setup.v4_metrics && (
            <div>
              <div className="text-xs text-gray-500 uppercase tracking-wider mb-2">Sweep Metrics</div>
              <MetricsPane m={setup.v4_metrics} />
            </div>
          )}
        </div>
      )}
    </div>
  )
}
