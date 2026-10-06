import type { Order } from '../types';
import { formatSlippage } from '../utils/slippage';

export function OrderSlippage({ order }: { order: Order }) {
    const percent = order.slippage_availability === 'available' && order.slippage_pct != null
        ? `${order.slippage_pct.toFixed(4)}%` : 'Unavailable';
    return <>
        {formatSlippage(order.slippage, order.slippage_availability, 4)}
        <span className="text-xs text-gray-500 ml-1">({percent})</span>
        <span className="block text-xs text-gray-500">
            {order.reference_price != null ? `Reference ${order.reference_price.toLocaleString()}` : 'Reference unavailable'}
        </span>
    </>;
}
