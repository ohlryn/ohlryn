import { Inbox } from 'lucide-react'
import type { ManagedOrder } from '../types/observation'
import { formatNumber, formatTimestamp } from '../utils/format'

export const ManagedOrderTable = ({ orders }: { orders: ManagedOrder[] }) => {
  if (orders.length === 0) {
    return (
      <div className="flex items-center justify-center gap-2 rounded-xl border border-border-subtle bg-surface-elevated p-8 text-sm text-gray-500">
        <Inbox className="h-4 w-4" /> No managed orders
      </div>
    )
  }
  return (
    <div className="overflow-x-auto rounded-xl border border-border-subtle">
      <table className="w-full text-left text-sm">
        <thead className="bg-surface-elevated text-xs uppercase tracking-wide text-gray-600">
          <tr>
            <th className="px-4 py-3">Instrument</th>
            <th className="px-4 py-3">Status</th>
            <th className="px-4 py-3">Side / type</th>
            <th className="px-4 py-3 text-right">Amount / filled</th>
            <th className="px-4 py-3 text-right">Price / average</th>
            <th className="px-4 py-3">Updated</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border-subtle bg-surface">
          {orders.map((order) => (
            <tr key={order.client_order_id} className="table-row-hover">
              <td className="px-4 py-3 font-semibold text-white">{order.instrument_id}</td>
              <td className="px-4 py-3 text-blue-300">{order.status}</td>
              <td className="px-4 py-3 text-gray-300">{order.side} · {order.order_type}{order.reduce_only ? ' · reduce-only' : ''}</td>
              <td className="px-4 py-3 text-right font-mono text-gray-300">{formatNumber(order.amount, 8)} / {formatNumber(order.filled_quantity, 8)}</td>
              <td className="px-4 py-3 text-right font-mono text-gray-300">{formatNumber(order.price)} / {formatNumber(order.average_fill_price)}</td>
              <td className="px-4 py-3 text-xs text-gray-500">{formatTimestamp(order.updated_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
