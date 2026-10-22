import { pnlLabel, qty, type ExitEstimate } from './model';

export const PnlEstimate = ({ estimate, currency, asset, label }: {
    estimate: ExitEstimate; currency: string; asset: string; label?: string;
}) => <span aria-label={label} title="Estimate excluding fees, funding and slippage. Full covers the remainder after fixed levels."
    className={`text-[10px] font-mono ${estimate.pnl == null ? 'text-gray-500' : estimate.pnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
    {pnlLabel(estimate.pnl, currency)}{estimate.quantity != null && <span className="text-gray-500"> · {qty(estimate.quantity)} {asset}</span>}
</span>;
