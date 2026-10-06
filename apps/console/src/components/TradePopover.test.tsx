import { render, screen } from '@testing-library/react';
import { describe, it, expect } from 'vitest';
import { TradePopover } from './TradePopover';
import type { TradeHistory, RiskReferenceTrade } from '../types';

const trade: TradeHistory = {
    trade_id: 1, pair: 'BTC/USDT', side: 'LONG', type: 'MARKET',
    entry_price: 99, exit_price: 100, amount: 1,
    entry_time: '2026-10-07T00:00:00Z', exit_time: '2026-10-07T01:00:00Z',
    pnl: 1, pnl_pct: 1, exit_reason: null, is_open: false, leverage: 1,
    fees: 0, slippage: 0,
};

describe('live popover slippage', () => {
    it.each([
        [undefined, 0, 'Unavailable'],
        ['unavailable', 0, 'Unavailable'],
        ['partial', 3, 'Partial measurement'],
        ['available', 0, '0.00'],
        ['available', 1, '1.00'],
    ] as const)('distinguishes %s measurement', (availability, slippage, expected) => {
        render(<TradePopover data={{
            type: 'live', trade: { ...trade, slippage, slippage_availability: availability },
        }} x={0} y={0} onClose={() => {}} />);
        expect(screen.getByText('Fees / Slip').parentElement).toHaveTextContent(`0.00 / ${expected}`);
    });

    it('preserves the numeric backtest slippage contract', () => {
        const backtest: RiskReferenceTrade = {
            pair: trade.pair, side: trade.side, entry_price: 99, exit_price: 100,
            entry_date: trade.entry_time, exit_date: trade.exit_time,
            pnl: 1, pnl_pct: 1, amount: 1, stake_amount: 99, leverage: 1,
            fees: 0, slippage: 2, duration: 3600, flags: [],
        };
        render(<TradePopover data={{ type: 'bt', trade: backtest }} x={0} y={0} onClose={() => {}} />);
        expect(screen.getByText('Fees / Slip').parentElement).toHaveTextContent('0.00 / 2.00');
    });
});
