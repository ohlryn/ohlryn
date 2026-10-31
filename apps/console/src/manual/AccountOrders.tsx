import { useState } from 'react';
import type { AccountOrderObservation } from '../types';
import { fmt, qty, openAccountOrder } from './model';
import { originDetailLabel, originLabel } from './provenance';

const key = (row: AccountOrderObservation) => `${row.instrument_id}:${row.order_family}:${row.venue_order_id}`;

export function AccountOrders({orders, errors, onCancel, excludeClientIds = [], history = false, truncated = false}: {orders: AccountOrderObservation[]; errors: Record<string, string>; onCancel?: (order: AccountOrderObservation) => void; excludeClientIds?: string[]; history?: boolean; truncated?: boolean}) {
    const [all, setAll] = useState(history);
    const [selected, setSelected] = useState<string | null>(null);
    const account = orders.filter(row => !excludeClientIds.includes(row.client_order_id) && (row.owner === 'manual' || row.owner === 'uncertain' || row.owner === 'venue_system'));
    const shown = account.filter(row => all || openAccountOrder(row));
    const detail = account.find(row => key(row) === selected);
    return <section aria-label="Exchange order activity" className="border-t border-border-subtle">
        <div className="flex items-center justify-between gap-3 px-3 py-2">
            <h3 className="text-xs font-semibold text-gray-300">Exchange order activity</h3>
            <div className="flex gap-1 text-[11px]">{[false,true].map(value => <button key={String(value)} type="button" aria-pressed={all === value} onClick={() => setAll(value)} className={`px-2 py-1 rounded ${all === value ? 'bg-blue-500/15 text-blue-300' : 'text-gray-500 hover:text-gray-300'}`}>{value ? 'All states' : 'Open'}</button>)}</div>
        </div>
        {Object.entries(errors).map(([symbol, reason]) => <p key={symbol} role="status" className="px-3 py-1 text-xs text-amber-400">{symbol} · {reason.replaceAll('_',' ')}. Attribution is pending; recorded evidence is retained.</p>)}
        {truncated && <p className="px-3 py-1 text-xs text-gray-500">Past activity is limited here. Open Order History to load older recorded orders.</p>}
        <div className="overflow-x-auto"><table className="w-full text-left text-xs text-gray-400">
            <thead className="text-[10px] uppercase text-gray-500 bg-surface-elevated"><tr>{['Pair','Type / side','Source','Amount / filled','Price','State',''].map(title=><th key={title} className="px-3 py-1.5 font-semibold">{title}</th>)}</tr></thead>
            <tbody>{shown.map(row=><tr key={key(row)} className="border-t border-border-subtle">
                <td className="px-3 py-2 whitespace-nowrap">{row.instrument_id}<div className="text-[10px] text-gray-600">{row.order_family} #{row.venue_order_id}</div></td>
                <td className="px-3 py-2">{row.order_type}<div className={row.side==='buy'?'text-green-400':'text-red-400'}>{row.side.toUpperCase()}</div></td>
                <td className="px-3 py-2 text-blue-300 whitespace-nowrap">{originLabel(row.origin)}</td>
                <td className="px-3 py-2 font-mono">{row.close_position ? 'Account full' : qty(row.quantity)} / {qty(row.filled_quantity)}</td>
                <td className="px-3 py-2 font-mono">{row.price > 0 ? fmt(row.price) : 'market'}</td>
                <td className="px-3 py-2 whitespace-nowrap">{row.conditional_triggered && openAccountOrder(row) ? 'triggered' : row.status.replaceAll('_',' ')}</td>
                <td className="px-3 py-2 whitespace-nowrap"><button type="button" onClick={()=>setSelected(key(row))} className="text-blue-400 hover:text-blue-300">Details</button>
                    {onCancel && openAccountOrder(row) && !row.conditional_triggered && row.owner === 'manual' && row.origin === 'venue_external' && row.cancel_fingerprint && <button type="button" aria-label={`Cancel selected ${row.order_type} ${row.instrument_id} ${row.venue_order_id}`} onClick={() => onCancel(row)} className="ml-3 text-red-400 hover:text-red-300">×</button>}
                </td>
            </tr>)}</tbody>
        </table>{!shown.length && <p className="px-3 py-4 text-xs text-gray-600">No {all ? 'recorded' : 'open'} exchange orders</p>}</div>
        {detail && <section aria-label="Account order details" className="m-3 rounded border border-border-subtle bg-surface-elevated p-3 text-xs">
            <div className="flex justify-between gap-3 mb-2"><strong className="text-gray-300">Original source · {originLabel(detail.origin)}</strong><button type="button" aria-label="Close account order details" onClick={()=>setSelected(null)} className="text-gray-500">×</button></div>
            <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-gray-400 break-all">
                <dt>Venue order</dt><dd>{detail.order_family} #{detail.venue_order_id}</dd>
                <dt>Client ID</dt><dd>{detail.client_order_id || 'Unknown'}</dd>
                <dt>Detected source</dt><dd>{originDetailLabel(detail.origin_detail)}</dd>
                <dt>Parent</dt><dd>{detail.parent_order_id || detail.parent_client_order_id || '—'}</dd>
                <dt>Triggered child</dt><dd>{detail.actual_order_id || '—'}</dd>
                <dt>Collected via</dt><dd>{(detail.collection_paths ?? [detail.collection_path]).join(' / ').toUpperCase()}</dd>
                <dt>Exchange updated</dt><dd>{new Date(detail.updated_at).toLocaleString()}</dd>
                <dt>Position side</dt><dd>{detail.position_side_known ? detail.position_side : 'Unknown'}</dd>
                <dt>Reduce only</dt><dd>{detail.reduce_only == null ? 'Unknown' : detail.reduce_only ? 'Yes' : 'No'}</dd>
                <dt>Close all</dt><dd>{detail.close_position_known ? detail.close_position ? 'Yes' : 'No' : 'Unknown'}</dd>
            </dl>
            {detail.actions.length > 0 && <div className="mt-3 border-t border-border-subtle pt-2"><h4 className="text-gray-500 mb-1">Subsequent actions</h4>{detail.actions.map(action=><p key={action.request_id} className="text-gray-300">{originLabel(action.via)} · {action.action} · {action.status} <span className="text-gray-600">{new Date(action.at).toLocaleString()}</span></p>)}</div>}
        </section>}
    </section>;
}
