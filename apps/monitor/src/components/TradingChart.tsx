import type { InstrumentMonitorObservation } from '../types/observation'
import { formatNumber } from '../utils/format'

const WIDTH = 1_000
const HEIGHT = 340
const PADDING = 30

export const TradingChart = ({ instrument }: { instrument: InstrumentMonitorObservation }) => {
  const candles = instrument.candles.slice(-100)
  if (candles.length === 0) {
    return <div className="flex h-80 items-center justify-center text-sm text-gray-600">No closed candles recorded.</div>
  }
  const low = Math.min(...candles.map((candle) => candle.low))
  const high = Math.max(...candles.map((candle) => candle.high))
  const range = high - low || 1
  const step = (WIDTH - PADDING * 2) / candles.length
  const bodyWidth = Math.max(Math.min(step * 0.65, 12), 1)
  const y = (value: number) => HEIGHT - PADDING - ((value - low) / range) * (HEIGHT - PADDING * 2)
  const current = instrument.current_price.value

  return (
    <div>
      <div className="mb-3 flex items-baseline justify-between gap-3">
        <h3 className="font-mono text-sm font-semibold text-gray-200">{instrument.instrument_id}</h3>
        <span className="font-mono text-sm text-blue-300">
          {instrument.current_price.availability === 'available' && current !== null
            ? formatNumber(current, 4)
            : instrument.current_price.reason ?? instrument.current_price.availability}
        </span>
      </div>
      <svg role="img" aria-label={`${instrument.instrument_id} candlestick chart`} viewBox={`0 0 ${WIDTH} ${HEIGHT}`} className="h-80 w-full">
        {[0.25, 0.5, 0.75].map((ratio) => <line key={ratio} x1={PADDING} x2={WIDTH - PADDING} y1={PADDING + ratio * (HEIGHT - PADDING * 2)} y2={PADDING + ratio * (HEIGHT - PADDING * 2)} stroke="#232838" />)}
        {candles.map((candle, index) => {
          const x = PADDING + step * (index + 0.5)
          const rising = candle.close >= candle.open
          const color = rising ? '#34d399' : '#f87171'
          const top = y(Math.max(candle.open, candle.close))
          const bottom = y(Math.min(candle.open, candle.close))
          return <g key={candle.open_time}><line x1={x} x2={x} y1={y(candle.high)} y2={y(candle.low)} stroke={color} /><rect x={x - bodyWidth / 2} y={top} width={bodyWidth} height={Math.max(bottom - top, 1)} fill={color}><title>{`${candle.open_time} O ${candle.open} H ${candle.high} L ${candle.low} C ${candle.close}`}</title></rect></g>
        })}
        {instrument.current_price.availability === 'available' && current !== null && current >= low && current <= high && <line x1={PADDING} x2={WIDTH - PADDING} y1={y(current)} y2={y(current)} stroke="#60a5fa" strokeDasharray="5 4" />}
      </svg>
      <div className="flex justify-between text-xs text-gray-600"><span>{new Date(candles[0]!.open_time).toLocaleString()}</span><span>{new Date(candles.at(-1)!.open_time).toLocaleString()}</span></div>
    </div>
  )
}
