import type { CumulativePerformancePoint } from '../types/observation'
import { formatNumber } from '../utils/format'

const WIDTH = 900
const HEIGHT = 260
const PADDING = 28

export const PerformanceChart = ({ points }: { points: CumulativePerformancePoint[] }) => {
  if (points.length === 0) {
    return (
      <div className="flex h-64 items-center justify-center text-sm text-gray-600">
        No closed trades recorded.
      </div>
    )
  }
  const values = points.map((point) =>
    point.net_realized_pnl.availability === 'available' && point.net_realized_pnl.value !== null
      ? point.net_realized_pnl.value
      : point.gross_realized_pnl,
  )
  const low = Math.min(0, ...values)
  const high = Math.max(0, ...values)
  const range = high - low || 1
  const x = (index: number) =>
    PADDING + (index / Math.max(points.length - 1, 1)) * (WIDTH - PADDING * 2)
  const y = (value: number) =>
    HEIGHT - PADDING - ((value - low) / range) * (HEIGHT - PADDING * 2)
  const path = values.map((value, index) => `${index === 0 ? 'M' : 'L'}${x(index)},${y(value)}`).join(' ')

  return (
    <div>
      <svg
        role="img"
        aria-label="Cumulative realized performance"
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        className="h-64 w-full overflow-visible"
      >
        <line x1={PADDING} x2={WIDTH - PADDING} y1={y(0)} y2={y(0)} stroke="#333952" />
        <path d={path} fill="none" stroke="#3b82f6" strokeWidth="3" strokeLinejoin="round" />
        {values.map((value, index) => (
          <circle key={points[index]?.trade_id} cx={x(index)} cy={y(value)} r="3" fill="#60a5fa">
            <title>{`${points[index]?.at}: ${formatNumber(value, 2)}`}</title>
          </circle>
        ))}
      </svg>
      <div className="flex justify-between text-xs text-gray-600">
        <span>{points[0]?.at ? new Date(points[0].at).toLocaleDateString() : ''}</span>
        <span>{points.at(-1)?.at ? new Date(points.at(-1)!.at).toLocaleDateString() : ''}</span>
      </div>
    </div>
  )
}
