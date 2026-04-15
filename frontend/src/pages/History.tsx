import { useEffect, useState } from 'react'
import type { Setup } from '../lib/types'
import { fmt, TERMINAL_STATES } from '../lib/types'
import { TradeCard } from '../components/TradeCard'

export function History() {
  const [setups, setSetups] = useState<Setup[]>([])
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    fetch('/api/setups/history?limit=100')
      .then(r => r.json())
      .then((data: Setup[]) => setSetups(data))
      .catch(console.error)
      .finally(() => setLoading(false))
  }, [])

  const closed = setups.filter(s => TERMINAL_STATES.has(s.state))
  const winners = closed.filter(s => (s.realized_pnl ?? 0) > 0)
  const losers = closed.filter(s => (s.realized_pnl ?? 0) < 0)
  const totalPnl = closed.reduce((acc, s) => acc + (s.realized_pnl ?? 0), 0)
  const winRate = closed.length > 0 ? (winners.length / closed.length) * 100 : null
  const highConviction = closed.filter(s => s.v4_metrics?.conviction === 'HIGH')
  const highConvWinRate = highConviction.length > 0
    ? (highConviction.filter(s => (s.realized_pnl ?? 0) > 0).length / highConviction.length) * 100
    : null

  if (loading) {
    return <div className="p-4 text-gray-500 text-sm">Loading history…</div>
  }

  return (
    <div className="p-4 space-y-4 overflow-y-auto h-full">
      {/* Summary stats */}
      {closed.length > 0 && (
        <div className="grid grid-cols-2 sm:grid-cols-5 gap-3">
          {[
            { label: 'Closed Trades', value: closed.length.toString() },
            { label: 'Win Rate', value: winRate != null ? `${winRate.toFixed(0)}%` : '—' },
            {
              label: 'Total PnL',
              value: `${totalPnl >= 0 ? '+' : ''}$${fmt(totalPnl, 2)}`,
              color: totalPnl >= 0 ? 'text-green-400' : 'text-red-400',
            },
            { label: 'W / L', value: `${winners.length} / ${losers.length}` },
            {
              label: 'HIGH Win Rate',
              value: highConvWinRate != null ? `${highConvWinRate.toFixed(0)}%` : '—',
              sub: `${highConviction.length} trades`,
              color: 'text-emerald-400',
            },
          ].map(stat => (
            <div key={stat.label} className="bg-gray-900 border border-gray-800 rounded p-3">
              <div className="text-xs text-gray-500">{stat.label}</div>
              <div className={`text-lg font-bold font-mono ${stat.color ?? 'text-white'}`}>{stat.value}</div>
              {stat.sub && <div className="text-xs text-gray-600">{stat.sub}</div>}
            </div>
          ))}
        </div>
      )}

      {/* Trade cards */}
      <div className="space-y-2">
        {setups.map(setup => (
          <TradeCard key={setup.id} setup={setup} />
        ))}
        {setups.length === 0 && (
          <p className="text-center text-gray-600 py-8 text-sm">No trades yet.</p>
        )}
      </div>
    </div>
  )
}
