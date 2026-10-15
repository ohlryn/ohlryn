import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';
import { setPageVisibility } from '../test/pageVisibility';
import { UniverseView } from './UniverseView';
const mocks = vi.hoisted(() => ({ getUniverse: vi.fn(), resumePortfolio: vi.fn() }));
vi.mock('../services/api', () => mocks);
it('renders a candidate with unavailable rank and volume without a zero value or crash', async () => {
    mocks.getUniverse.mockResolvedValue({ strategy_id: 'fixture', entries: [{ pair: 'BTC/USDT:USDT',
        score: null, side: null, is_position: false, avg_dollar_volume: null }],
        last_rebalance: null, cached_pairs: 1, open_positions: 0 });
    render(<UniverseView connection={{ id: 'one', name: 'Fixture', url: 'http://localhost:9999' }} />);
    expect(await screen.findByText('BTC')).toBeInTheDocument();
    expect(screen.queryByText('$0')).not.toBeInTheDocument();
    expect(screen.queryByText('0.0000')).not.toBeInTheDocument();
});


it('offers no rebalance, which the engine has no command for', async () => {
    // The button only ever rendered disabled: the server always said
    // `rebalance: 'unavailable'`, because the command inbox refuses the action.
    mocks.getUniverse.mockResolvedValue({ strategy_id: 'fixture', entries: [],
        last_rebalance: null, cached_pairs: 0, open_positions: 0 });
    render(<UniverseView connection={{ id: 'one', name: 'Fixture', url: 'http://localhost:9999' }} />);
    expect(await screen.findByText('Universe')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /rebalance/i })).not.toBeInTheDocument();
});


it('polls the universe while visible, not while hidden, and once more when shown again', async () => {
    vi.useFakeTimers();
    try {
        mocks.getUniverse.mockReset();
        mocks.getUniverse.mockResolvedValue({ strategy_id: 'fixture', entries: [],
            last_rebalance: null, cached_pairs: 0, open_positions: 0 });
        const { unmount } = render(<UniverseView connection={{ id: 'one', name: 'Fixture', url: 'http://localhost:9999' }} />);
        await vi.advanceTimersByTimeAsync(0);
        expect(mocks.getUniverse).toHaveBeenCalledTimes(1);

        await vi.advanceTimersByTimeAsync(30_000);
        expect(mocks.getUniverse).toHaveBeenCalledTimes(2);

        setPageVisibility('hidden');
        await vi.advanceTimersByTimeAsync(300_000);
        expect(mocks.getUniverse).toHaveBeenCalledTimes(2);

        setPageVisibility('visible');
        await vi.advanceTimersByTimeAsync(0);
        expect(mocks.getUniverse).toHaveBeenCalledTimes(3);

        unmount();
        expect(vi.getTimerCount()).toBe(0);
    } finally {
        vi.useRealTimers();
    }
});


const connection = { id: 'one', name: 'Fixture', url: 'http://localhost:9999' };

it('offers to resume a rebalance that stopped short, and says why it stopped', async () => {
    mocks.getUniverse.mockReset();
    mocks.resumePortfolio.mockReset();
    mocks.getUniverse.mockResolvedValue({ strategy_id: 'lt', entries: [], cached_pairs: 0, open_positions: 0,
        last_rebalance: { status: 'INCOMPLETE', halted: true,
            reason: 'start window ended with the target unfinished (SPY)' } });
    mocks.resumePortfolio.mockResolvedValue({});
    render(<UniverseView connection={connection} />);

    expect(await screen.findByText('Rebalance stopped')).toBeInTheDocument();
    expect(screen.getByText('start window ended with the target unfinished (SPY)')).toBeInTheDocument();
    const read = mocks.getUniverse.mock.calls.length;
    await userEvent.click(screen.getByRole('button', { name: 'Resume rebalance' }));
    // It sends orders, so it is confirmed first.
    expect(mocks.resumePortfolio).not.toHaveBeenCalled();
    const dialog = screen.getByRole('dialog', { name: 'Confirm' });
    expect(dialog).toHaveTextContent("Resume lt's rebalance? Its remaining orders are quoted again from the first step.");
    await userEvent.click(within(dialog).getByRole('button', { name: 'Resume' }));
    expect(mocks.resumePortfolio).toHaveBeenCalledWith(connection, 'lt');
    // Read again, so the stopped state goes once the run has resumed it.
    await waitFor(() => expect(mocks.getUniverse.mock.calls.length).toBeGreaterThan(read));
});

it('names a rebalance carried to the next session and shows a refused resume', async () => {
    mocks.getUniverse.mockReset();
    mocks.resumePortfolio.mockReset();
    mocks.getUniverse.mockResolvedValue({ strategy_id: 'lt', entries: [], cached_pairs: 0, open_positions: 0,
        last_rebalance: { status: 'INCOMPLETE', carried: { session: '2026-11-02', orders: ['SPY BUY 3 @ 581.2'] },
            reason: 'limit orders unfilled at the 50 bps ceiling' } });
    mocks.resumePortfolio.mockRejectedValue(new Error('portfolio_orders_pending'));
    render(<UniverseView connection={connection} />);

    expect(await screen.findByText('Rebalance carried to the next session')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Resume rebalance' }));
    await userEvent.click(within(screen.getByRole('dialog', { name: 'Confirm' })).getByRole('button', { name: 'Resume' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('portfolio_orders_pending');
});

it('offers no resume for a rebalance that is running or done', async () => {
    mocks.getUniverse.mockReset();
    for (const status of ['RUNNING', 'COMPLETE']) {
        mocks.getUniverse.mockResolvedValue({ strategy_id: 'lt', entries: [], cached_pairs: 0, open_positions: 0,
            last_rebalance: { status } });
        const { unmount } = render(<UniverseView connection={connection} />);
        expect(await screen.findByText('Universe')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Resume rebalance' })).not.toBeInTheDocument();
        unmount();
    }
});
