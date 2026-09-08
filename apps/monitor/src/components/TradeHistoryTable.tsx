import { Inbox } from 'lucide-react'
import type { Trade } from '../types/observation'
import { formatNumber, formatTimestamp } from '../utils/format'

const actualFee = (trade: Trade): string => {
  if (trade.actual_fee.availability !== 'available' || trade.actual_fee.value === null) {
    return `Not recorded · ${trade.actual_fee.reason ?? trade.actual_fee.availability}`
  }
  return formatNumber(trade.actual_fee.value, 8)
}

export const TradeHistoryTable = ({ trades }: { trades: Trade[] }) => {
  if (trades.length === 0) {
    return (
      <div className="flex items-center justify-center gap-2 rounded-xl border border-border-subtle bg-surface-elevated p-8 text-sm text-gray-500">
        <Inbox className="h-4 w-4" /> No trades recorded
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
            <th className="px-4 py-3 text-right">Entry / exit</th>
            <th className="px-4 py-3 text-right">PnL</th>
            <th className="px-4 py-3">Actual fee</th>
            <th className="px-4 py-3">Opened / closed</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border-subtle bg-surface">
          {trades.map((trade, index) => (
            <tr key={`${trade.trade_id ?? 'trade'}-${index}`} className="table-row-hover">
              <td className="px-4 py-3 font-semibold text-white">{trade.instrument_id}</td>
              <td className="px-4 py-3 uppercase text-gray-300">{trade.side}</td>
              <td className="px-4 py-3 text-right font-mono text-gray-300">
                {formatNumber(trade.entry_price)} / {formatNumber(trade.exit_price)}
              </td>
              <td className={`px-4 py-3 text-right font-mono font-semibold ${trade.pnl > 0 ? 'text-emerald-400' : trade.pnl < 0 ? 'text-red-400' : 'text-gray-400'}`}>
                {formatNumber(trade.pnl)} ({formatNumber(trade.pnl_percent, 2)}%)
              </td>
              <td className="px-4 py-3 text-xs text-amber-300">{actualFee(trade)}</td>
              <td className="px-4 py-3 text-xs text-gray-500">
                {formatTimestamp(trade.opened_at)}<br />{formatTimestamp(trade.closed_at)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
