import { useEffect, useRef } from 'react'
import { createChart, LineStyle } from 'lightweight-charts'
import type { OHLCVCandle, Setup } from '../lib/types'

interface MiniChartProps {
  candles: OHLCVCandle[]
  setup: Setup
}

export function MiniChart({ candles, setup }: MiniChartProps) {
  const containerRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!containerRef.current || candles.length === 0) return

    const chart = createChart(containerRef.current, {
      width: containerRef.current.clientWidth,
      height: 200,
      layout: {
        background: { color: '#111827' },
        textColor: '#9ca3af',
      },
      grid: {
        vertLines: { color: '#1f2937' },
        horzLines: { color: '#1f2937' },
      },
      crosshair: {
        vertLine: { color: '#374151' },
        horzLine: { color: '#374151' },
      },
      rightPriceScale: {
        borderColor: '#374151',
      },
      timeScale: {
        borderColor: '#374151',
        timeVisible: true,
        secondsVisible: false,
      },
    })

    // Candlestick series (v4 API)
    const candleSeries = chart.addCandlestickSeries({
      upColor: '#22c55e',
      downColor: '#ef4444',
      borderUpColor: '#22c55e',
      borderDownColor: '#ef4444',
      wickUpColor: '#22c55e',
      wickDownColor: '#ef4444',
    })

    candleSeries.setData(
      candles.map(c => ({
        time: Math.floor(c.t / 1000) as any,
        open: c.o,
        high: c.h,
        low: c.l,
        close: c.c,
      }))
    )

    // Overlay price lines — entry, SL, TPs, liquidity level
    const first = Math.floor(candles[0].t / 1000)
    const last = Math.floor(candles[candles.length - 1].t / 1000)

    const overlays: { value: number | null; color: string; label: string }[] = [
      { value: setup.entry_price_actual, color: '#60a5fa', label: 'Entry' },
      { value: setup.stop_price,         color: '#f87171', label: 'SL' },
      { value: setup.liquidity_level,    color: '#fbbf24', label: 'Level' },
      { value: setup.tp1_price,          color: '#34d399', label: 'TP1' },
      { value: setup.tp2_price,          color: '#6ee7b7', label: 'TP2' },
      { value: setup.tp3_price,          color: '#a7f3d0', label: 'TP3' },
    ]

    for (const o of overlays) {
      if (o.value == null) continue
      const line = chart.addLineSeries({
        color: o.color,
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        priceLineVisible: false,
        lastValueVisible: true,
        title: o.label,
      })
      line.setData([
        { time: first as any, value: o.value },
        { time: last as any, value: o.value },
      ])
    }

    chart.timeScale().fitContent()

    const handleResize = () => {
      if (containerRef.current) {
        chart.applyOptions({ width: containerRef.current.clientWidth })
      }
    }
    window.addEventListener('resize', handleResize)

    return () => {
      window.removeEventListener('resize', handleResize)
      chart.remove()
    }
  }, [candles, setup])

  if (candles.length === 0) {
    return (
      <div className="h-[200px] flex items-center justify-center bg-gray-950 rounded text-gray-600 text-xs">
        No chart data (paper mode or live data unavailable)
      </div>
    )
  }

  return <div ref={containerRef} className="w-full rounded overflow-hidden" />
}
