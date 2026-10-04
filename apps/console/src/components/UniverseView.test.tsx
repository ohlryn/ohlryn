import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { setPageVisibility } from '../test/pageVisibility';
import { UniverseView } from './UniverseView';
const mocks = vi.hoisted(() => ({ getUniverse: vi.fn() }));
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
