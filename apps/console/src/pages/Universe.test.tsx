import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { expect, it, vi } from 'vitest';
import { Universe } from './Universe';
const connection = { id: 'one', name: 'Fixture', url: 'http://localhost:9999' };
vi.mock('../store/connectionStore', () => ({ useConnectionStore: () => ({connections: [connection]}) }));
vi.mock('../services/api', () => ({getBots: vi.fn(async () => ({bots:[{is_running:true}]}))}));
vi.mock('../components/UniverseView', () => ({UniverseView: ({isBotRunning}: {isBotRunning: boolean | null}) =>
    <button disabled={isBotRunning !== true}>Force Rebalance</button>}));
it('loads actual runtime status when opening the universe directly', async () => {
    render(<MemoryRouter initialEntries={['/universe/one']}><Routes>
        <Route path="/universe/:connectionId" element={<Universe />} />
    </Routes></MemoryRouter>);
    await vi.waitFor(() => expect(screen.getByRole('button', {name:'Force Rebalance'})).toBeEnabled());
});
