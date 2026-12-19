import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { useVenue, useVenueStore, venueOf } from './useVenue';
import { useConnectionStore } from '../store/connectionStore';
import { PositionTable } from '../components/PositionTable';
import { TradeHistoryTable } from '../components/TradeHistoryTable';
import { StrategyOrderPanel } from '../components/StrategyOrderPanel';
import { OrderTicket } from '../manual/OrderTicket';
import { refusal } from '../manual/model';
import type { Position, TradeHistory } from '../types';
import * as api from '../services/api';

const CONNECTION = { id: 'conn-1', name: 'kis', url: 'http://venue.invalid' };

/** A screen under one connection's route, its venue already read. */
function underConnection(children: ReactNode, facts?: { currency: string | null; cash_account: boolean }) {
    useConnectionStore.setState({ connections: [CONNECTION] });
    useVenueStore.setState({ facts: facts ? { [CONNECTION.id]: facts } : {}, loading: {}, absent: {} });
    return render(
        <MemoryRouter initialEntries={['/bot/conn-1/AAPL']}>
            <Routes>
                <Route path="/bot/:connectionId/:pair" element={children} />
            </Routes>
        </MemoryRouter>,
    );
}

const KIS = { currency: 'USD', cash_account: true };
const BINANCE = { currency: 'USDT', cash_account: false };

const position: Position = {
    pair: 'AAPL', side: 'LONG', amount: 3, entry_price: 200, current_price: 210,
    unrealized_pnl: 30, unrealized_pnl_pct: 5, leverage: 1, entry_time: '2026-10-14T13:31:00Z',
    stop_loss: null, take_profit: null, take_profit_percent: null, orders: [], funding_fee: 0,
};

const trade = {
    trade_id: 1, pair: 'AAPL', side: 'LONG', type: 'live', entry_price: 200, exit_price: 210, amount: 3,
    entry_time: '2026-10-14T13:31:00Z', exit_time: '2026-10-15T13:31:00Z', pnl: 30, pnl_pct: 5,
    exit_reason: 'rebalance', is_open: false, leverage: 1, fees: 0.1, funding_fee: 0, total_costs: 0.1,
    net_pnl: 29.9, slippage: 0,
} as TradeHistory;

afterEach(() => {
    vi.restoreAllMocks();
});

const WithVenue = ({ children }: { children: (venue: ReturnType<typeof useVenue>) => React.ReactNode }) =>
    children(useVenue());

describe('venueOf', () => {
    it('reads an unknown venue as the margin venue every crypto screen was written for', () => {
        expect(venueOf(undefined)).toEqual({ unit: 'USDT', cashAccount: false });
        expect(venueOf({ currency: null, cash_account: false })).toEqual({ unit: 'USDT', cashAccount: false });
    });

    it('names a cash account in its own currency, and nothing before it is read', () => {
        expect(venueOf(KIS)).toEqual({ unit: 'USD', cashAccount: true });
        expect(venueOf({ currency: null, cash_account: true })).toEqual({ unit: '', cashAccount: true });
    });
});

describe('useVenue', () => {
    it('asks the connection once and stops once the currency is known', async () => {
        const getVenue = vi.spyOn(api, 'getVenue').mockResolvedValue(KIS);
        const Probe = () => {
            const { unit, cashAccount } = useVenue();
            return <span>{`${unit}:${cashAccount}`}</span>;
        };
        underConnection(<Probe />);

        await waitFor(() => expect(screen.getByText('USD:true')).toBeInTheDocument());
        expect(getVenue).toHaveBeenCalledTimes(1);
        expect(getVenue.mock.calls[0][0]).toMatchObject({ id: 'conn-1' });
    });
});

describe('useVenue against a server without /venue', () => {
    it('keeps the margin-venue reading and does not ask again', async () => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        try {
            const getVenue = vi.spyOn(api, 'getVenue').mockRejectedValue({ response: { status: 404 } });
            const Probe = () => {
                const { unit, cashAccount } = useVenue();
                return <span>{`${unit}:${cashAccount}`}</span>;
            };
            underConnection(<Probe />);
            await waitFor(() => expect(getVenue).toHaveBeenCalledTimes(1));
            await vi.advanceTimersByTimeAsync(120_000);
            expect(getVenue).toHaveBeenCalledTimes(1);
            expect(screen.getByText('USDT:false')).toBeInTheDocument();
        } finally {
            vi.useRealTimers();
        }
    });
});

describe('a cash account on screen', () => {
    it('shows no leverage or funding column for positions, and both for a margin venue', () => {
        const { unmount } = underConnection(<WithVenue>{venue => <PositionTable venue={venue} positions={[position]} onClosePosition={vi.fn()} />}</WithVenue>, KIS);
        expect(screen.queryByText('Lev')).toBeNull();
        expect(screen.queryByText('Funding')).toBeNull();
        expect(screen.queryByText('1x')).toBeNull();
        unmount();

        underConnection(<WithVenue>{venue => <PositionTable venue={venue} positions={[position]} onClosePosition={vi.fn()} />}</WithVenue>, BINANCE);
        expect(screen.getByText('Lev')).toBeInTheDocument();
        expect(screen.getByText('Funding')).toBeInTheDocument();
    });

    it('shows no leverage or funding column in the trade history', () => {
        underConnection(<WithVenue>{venue => <TradeHistoryTable venue={venue} trades={[trade]} />}</WithVenue>, KIS);
        expect(screen.queryByText('Lev')).toBeNull();
        expect(screen.queryByText('Funding')).toBeNull();
        expect(screen.getByText('29.90')).toBeInTheDocument();
    });

    it('offers a strategy order no short and no leverage, counted in the venue currency', () => {
        const props = {
            strategyId: 'lt_stable', pair: 'AAPL', currentPrice: 210, leverage: 1, lastDecision: null,
            strategyBlocked: false, operatorBlocked: false, onManualEntry: vi.fn(), onManualAdd: vi.fn(),
            onManualReduce: vi.fn(), onClose: vi.fn(), onBlock: vi.fn(),
        };
        const { unmount } = underConnection(<WithVenue>{venue => <StrategyOrderPanel venue={venue} {...props} currentPosition={null} />}</WithVenue>, KIS);
        expect(screen.getByRole('button', { name: 'LONG' })).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'SHORT' })).toBeNull();
        expect(screen.queryByText('1x')).toBeNull();
        unmount();

        underConnection(<WithVenue>{venue => <StrategyOrderPanel venue={venue} {...props} currentPosition={position} />}</WithVenue>, KIS);
        expect(screen.getByPlaceholderText('USD')).toBeInTheDocument();
        expect(screen.getByText(/600\.00 USD$/)).toBeInTheDocument();
    });

    it('gives a manual order no leverage, margin or short, and prices it in the venue currency', () => {
        const ticket = {
            side: null, orderType: 'limit' as const, price: '', size: '', unit: 'base' as const, leverage: 1, tpsl: false, levels: [],
        };
        underConnection(
            <WithVenue>{venue => <OrderTicket venue={venue}
                instrument="AAPL" ticket={ticket} onChange={vi.fn()} quote={null} available={1000} wallet={1000}
                equity={1000} marginPolicy="cash" blocks={[]} onPlace={vi.fn()} sending={false} failure={null}
            />}</WithVenue>,
            KIS,
        );
        expect(screen.queryByLabelText('Leverage')).toBeNull();
        expect(screen.queryByText('cash')).toBeNull();
        expect(screen.getByRole('button', { name: 'Buy' })).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: /Short/ })).toBeNull();
        expect(screen.getByText('Cost')).toBeInTheDocument();
        expect(screen.getByText(/1,000\.00 USD$/)).toBeInTheDocument();
    });
});

describe('refusal', () => {
    it('names a cash account short of cash, in its own currency', () => {
        const ticket = { side: null, orderType: 'limit' as const, price: '10', size: '1', unit: 'base' as const, leverage: 1, tpsl: false, levels: [] };
        const quote = { tradable: true, min_quantity: null, min_notional: 5 } as unknown as Parameters<typeof refusal>[3];
        const venue = { unit: 'USD', cashAccount: true };
        expect(refusal('long', ticket, { price: 10, quantity: 0.1, notional: 1, margin: 1, max: 1 }, quote, 100, [], 'AAPL', venue))
            .toBe('Below the venue minimum order value of 5 USD');
        expect(refusal('long', ticket, { price: 10, quantity: 1, notional: 10, margin: 10, max: 1 }, quote, 5, [], 'AAPL', venue))
            .toBe('Not enough available cash');
    });
});
