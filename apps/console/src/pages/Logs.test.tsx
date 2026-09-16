import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, expect, it, vi } from 'vitest';
import { Logs } from './Logs';

const mocks = vi.hoisted(() => ({
    getLogs: vi.fn(), poll: undefined as undefined | (() => Promise<void>),
    connection: { id: 'one', name: 'Fixture', url: 'http://localhost:9999' },
}));
vi.mock('../services/api', () => ({ getLogs: mocks.getLogs }));
vi.mock('../store/connectionStore', () => ({ useConnectionStore: () => ({ connections: [mocks.connection] }) }));
vi.mock('../hooks/usePolling', () => ({ usePolling: (fn: () => Promise<void>, _ms: number, enabled: boolean) => {
    mocks.poll = enabled ? fn : undefined;
} }));
beforeEach(() => { mocks.getLogs.mockReset(); mocks.poll = undefined; });
const mount = () => render(<MemoryRouter initialEntries={['/logs/one']}>
    <Routes><Route path="/logs/:connectionId" element={<Logs />} /></Routes>
</MemoryRouter>);

it('polls after an empty initial log and appends subsequent entries', async () => {
    mocks.getLogs.mockResolvedValueOnce({ lines: [], cursor: 0, file_name: 'operator.db', cursor_kind: 'entry_id' });
    mount();
    await screen.findByText('No log data available');
    expect(mocks.poll).toBeDefined();
    mocks.getLogs.mockResolvedValueOnce({ lines: ['[INFO] connected'], cursor: 1, file_name: 'operator.db', cursor_kind: 'entry_id' });
    await act(async () => { await mocks.poll!(); });
    expect(screen.getByText('[INFO] connected')).toBeInTheDocument();
});

it('resets an old byte cursor when the server switches to native entries, preserving the level filter', async () => {
    mocks.getLogs.mockResolvedValueOnce({ lines: ['[INFO] old'], cursor: 9876, file_name: 'live.log' });
    mount();
    await screen.findByText('[INFO] old');
    mocks.getLogs.mockResolvedValueOnce({ lines: ['[ERROR] old'], cursor: 9876, file_name: 'live.log' });
    fireEvent.click(screen.getByRole('button', { name: 'ERROR' }));
    await screen.findByText('[ERROR] old');
    mocks.getLogs.mockResolvedValueOnce({ lines: [], cursor: 9876, file_name: 'operator.db', cursor_kind: 'entry_id' });
    mocks.getLogs.mockResolvedValueOnce({ lines: ['[ERROR] new'], cursor: 2, file_name: 'operator.db', cursor_kind: 'entry_id' });
    await act(async () => { await mocks.poll!(); });
    expect(mocks.getLogs).toHaveBeenLastCalledWith(mocks.connection, 500, 0, 'ERROR', undefined);
    expect(screen.getByText('[ERROR] new')).toBeInTheDocument();
    expect(screen.queryByText('[ERROR] old')).not.toBeInTheDocument();
});
