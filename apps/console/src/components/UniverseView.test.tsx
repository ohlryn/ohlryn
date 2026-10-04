import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';
import { setPageVisibility } from '../test/pageVisibility';
import { UniverseView } from './UniverseView';
const mocks = vi.hoisted(() => ({ getUniverse: vi.fn(), triggerRebalance: vi.fn() }));
vi.mock('../services/api', () => mocks);
it('renders a candidate with unavailable rank and volume without a zero value or crash', async () => {
    mocks.getUniverse.mockResolvedValue({ strategy_id: 'fixture', entries: [{ pair: 'BTC/USDT:USDT',
        score: null, side: null, is_position: false, sl_exited: null,
        unrealized_pnl_pct: null, avg_dollar_volume: null }], rebal_date: null, next_rebalance: null,
        last_rebalance: null, rebalanced_today: null, cached_pairs: 1, open_positions: 0 });
    render(<UniverseView connection={{ id: 'one', name: 'Fixture', url: 'http://localhost:9999' }} />);
    expect(await screen.findByText('BTC')).toBeInTheDocument();
    expect(screen.queryByText('$0')).not.toBeInTheDocument();
    expect(screen.queryByText('0.0000')).not.toBeInTheDocument();
});


it('uses the displayed strategy for a confirmed force rebalance', async () => {
    mocks.getUniverse.mockImplementation((_connection, _signal, config) => Promise.resolve({
        strategy_id: config ?? 'alpha', strategies: ['alpha', 'beta'], entries: [], rebal_date: null,
        next_rebalance: null, last_rebalance: null, cached_pairs: 0, open_positions: 0,
    }));
    mocks.triggerRebalance.mockResolvedValue({});
    render(<UniverseView connection={{ id: 'one', name: 'Fixture', url: 'http://localhost:9999' }} />);
    const user = userEvent.setup();
    await user.selectOptions(await screen.findByLabelText('Universe strategy'), 'beta');
    await screen.findByDisplayValue('beta');
    await user.click(screen.getByRole('button', {name: 'Force Rebalance'}));
    await user.click(screen.getAllByRole('button', {name: 'Force Rebalance'})[0]);
    expect(mocks.triggerRebalance).toHaveBeenCalledWith(expect.any(Object), 'beta');
});


it('does not let a runtime that cannot rebalance be asked to', async () => {
    mocks.getUniverse.mockResolvedValue({ strategy_id: 'fixture', entries: [], rebal_date: null,
        next_rebalance: null, last_rebalance: null, rebalanced_today: null, cached_pairs: 0,
        open_positions: 0, availability: { selection: 'available', rebalance: 'unavailable' } });
    mocks.triggerRebalance.mockReset();
    render(<UniverseView connection={{ id: 'one', name: 'Fixture', url: 'http://localhost:9999' }} />);
    const button = await screen.findByRole('button', { name: 'Force Rebalance' });
    expect(button).toBeDisabled();
    await userEvent.setup().click(button);
    expect(mocks.triggerRebalance).not.toHaveBeenCalled();
});


it('treats an unrecognised rebalance availability as not supported', () => {
    // 선언을 deny-one-string으로 읽으면 'unknown' 같은 새 어휘가 허용으로 통과한다.
    // 그러면 명령이 거부되고, 그 거부가 "리밸런싱을 시도했다"로 읽힌다.
    mocks.getUniverse.mockResolvedValue({ strategy_id: 'fixture', entries: [], rebal_date: null,
        next_rebalance: null, last_rebalance: null, rebalanced_today: null, cached_pairs: 0,
        open_positions: 0, availability: { selection: 'available', rebalance: 'unknown' } });
    mocks.triggerRebalance.mockReset();
    render(<UniverseView connection={{ id: 'one', name: 'Fixture', url: 'http://localhost:9999' }} />);
    return screen.findByRole('button', { name: 'Force Rebalance' }).then(button => {
        expect(button).toBeDisabled();
    });
});


it('polls the universe while visible, not while hidden, and once more when shown again', async () => {
    vi.useFakeTimers();
    try {
        mocks.getUniverse.mockReset();
        mocks.getUniverse.mockResolvedValue({ strategy_id: 'fixture', entries: [], rebal_date: null,
            next_rebalance: null, last_rebalance: null, rebalanced_today: null, cached_pairs: 0,
            open_positions: 0 });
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
