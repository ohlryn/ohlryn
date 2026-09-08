import { Inbox } from 'lucide-react'
import type { Position } from '../types/observation'
import { formatNumber, formatTimestamp } from '../utils/format'

export const PositionTable = ({ positions }: { positions: Position[] }) => {
  if (positions.length === 0) {
    return (
      <div className="flex items-center justify-center gap-2 rounded-xl border border-border-subtle bg-surface-elevated p-8 text-sm text-gray-500">
        <Inbox className="h-4 w-4" /> No open positions
      </div>
    )
  }
  return (
    <div className="overflow-x-auto rounded-xl border border-border-subtle">
      <table className="w-full text-left text-sm">
        <thead className="bg-surface-elevated text-xs uppercase tracking-wide text-gray-600">
          <tr>
            <th className="px-4 py-3">Instrument</th>
            <th className="px-4 py-3">Side</th>
            <th className="px-4 py-3 text-right">Amount</th>
            <th className="px-4 py-3 text-right">Average</th>
            <th className="px-4 py-3 text-right">Stake</th>
            <th className="px-4 py-3 text-right">Leverage</th>
            <th className="px-4 py-3">Opened</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border-subtle bg-surface">
          {positions.map((position, index) => (
            <tr key={`${position.trade_id ?? 'open'}-${position.instrument_id}-${index}`} className="table-row-hover">
              <td className="px-4 py-3 font-semibold text-white">{position.instrument_id}</td>
              <td className={`px-4 py-3 font-semibold uppercase ${position.side.toLowerCase() === 'long' ? 'text-emerald-400' : 'text-red-400'}`}>
                {position.side}
              </td>
              <td className="px-4 py-3 text-right font-mono text-gray-300">{formatNumber(position.amount, 8)}</td>
              <td className="px-4 py-3 text-right font-mono text-gray-300">{formatNumber(position.average_price)}</td>
              <td className="px-4 py-3 text-right font-mono text-gray-300">{formatNumber(position.stake_amount)}</td>
              <td className="px-4 py-3 text-right font-mono text-gray-300">{position.leverage}×</td>
              <td className="px-4 py-3 text-gray-500">{formatTimestamp(position.opened_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
