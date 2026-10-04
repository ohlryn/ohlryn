import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { expect, it, vi } from 'vitest';
import { setPageVisibility } from '../test/pageVisibility';
import { Universe } from './Universe';
const connection = { id: 'one', name: 'Fixture', url: 'http://localhost:9999' };
vi.mock('../store/connectionStore', () => ({ useConnectionStore: () => ({connections: [connection]}) }));
const mocks = vi.hoisted(() => ({ getBots: vi.fn(async () => ({bots:[{is_running:true}]})) }));
vi.mock('../services/api', () => mocks);
vi.mock('../components/UniverseView', () => ({UniverseView: ({isBotRunning}: {isBotRunning: boolean | null}) =>
    <button disabled={isBotRunning !== true}>Force Rebalance</button>}));
it('loads actual runtime status when opening the universe directly', async () => {
    render(<MemoryRouter initialEntries={['/universe/one']}><Routes>
        <Route path="/universe/:connectionId" element={<Universe />} />
    </Routes></MemoryRouter>);
    await vi.waitFor(() => expect(screen.getByRole('button', {name:'Force Rebalance'})).toBeEnabled());
});

it('polls bot status while visible, not while hidden, and once more when shown again', async () => {
    vi.useFakeTimers();
    try {
        mocks.getBots.mockClear();
        const { unmount } = render(<MemoryRouter initialEntries={['/universe/one']}><Routes>
            <Route path="/universe/:connectionId" element={<Universe />} />
        </Routes></MemoryRouter>);
        await vi.advanceTimersByTimeAsync(0);
        expect(mocks.getBots).toHaveBeenCalledTimes(1);

        await vi.advanceTimersByTimeAsync(10_000);
        expect(mocks.getBots).toHaveBeenCalledTimes(2);

        setPageVisibility('hidden');
        await vi.advanceTimersByTimeAsync(60_000);
        expect(mocks.getBots).toHaveBeenCalledTimes(2);

        setPageVisibility('visible');
        await vi.advanceTimersByTimeAsync(0);
        expect(mocks.getBots).toHaveBeenCalledTimes(3);

        unmount();
        expect(vi.getTimerCount()).toBe(0);
    } finally {
        vi.useRealTimers();
    }
});
