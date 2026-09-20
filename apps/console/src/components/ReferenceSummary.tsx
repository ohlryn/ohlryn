import type { RiskReferenceTrade, RiskStatus } from '../types';

const time = (value: string | null | undefined) => value ? new Date(value).toLocaleString() : 'Unavailable';
const number = (value: number | null | undefined) => value == null ? 'Unavailable' : value.toFixed(2);

/** Historical results have their own availability; live risk never supplies these numbers. */
export function ReferenceSummary({ status, trades }: { status: RiskStatus; trades?: RiskReferenceTrade[] }) {
    const available = status.availability?.reference === 'available';
    return (
        <div className="space-y-1 text-xs" aria-label={`Reference backtest ${status.strategy_id}`}>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
                <span className="font-mono text-gray-300">{status.strategy_id}</span>
                {status.reference_identity && <span className="text-gray-400">{status.reference_identity.exchange}</span>}
                {available ? <>
                    <span>Backtest {status.reference_drawdown_basis === 'mtm_current' ? 'drawdown' : 'MDD'}: {number(status.reference_drawdown_pct)}{status.reference_drawdown_pct == null ? '' : '%'}</span>
                    <span>Trades: {status.reference_trade_count ?? 'Unavailable'}</span>
                    <span>Backtest equity: {number(status.reference_equity)}</span>
                </> : <span className="text-amber-400">Reference {status.availability?.reference ?? 'unavailable'}: {status.reference_reason ?? 'reference-unavailable'}</span>}
            </div>
            <p className="text-gray-500">Data through: {time(status.ref_data_end)} · Generated: {time(status.ref_generated_at)}</p>
            {status.reference_failure && <p className="text-amber-400">Last refresh: {time(status.reference_failure.attempted_at)} · {status.reference_failure.reason}</p>}
            {available && trades && <details className="pt-1">
                <summary className="cursor-pointer text-blue-300">Reference trade history ({trades.length})</summary>
                <div className="max-h-48 overflow-auto mt-2">
                    <table className="w-full text-left">
                        <caption className="text-left text-gray-500">Latest {Math.min(100, trades.length)} trades for this pair</caption>
                        <thead><tr><th>Pair</th><th>Side</th><th>Entry</th><th>Exit</th><th>PnL</th></tr></thead>
                        <tbody>{trades.slice(-100).reverse().map((trade, index) => <tr key={`${trade.pair}:${trade.entry_date}:${index}`}>
                            <td>{trade.pair}</td><td>{trade.side}</td><td>{time(trade.entry_date)}</td><td>{time(trade.exit_date)}</td><td>{number(trade.pnl)}</td>
                        </tr>)}</tbody>
                    </table>
                </div>
            </details>}
        </div>
    );
}
