import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { Capital } from './Capital';
import type { CapitalPageData } from '../types';

vi.mock('../store/connectionStore', () => {
    const connections = [{ id: 'conn-1', name: 'Test Bot', url: 'http://localhost:8000' }];
    return { useConnectionStore: () => ({ connections }) };
});

const mockGetCapital = vi.fn<(...args: unknown[]) => Promise<CapitalPageData>>();
const mockAdd = vi.fn().mockResolvedValue({});
const mockEdit = vi.fn().mockResolvedValue({});
const mockDelete = vi.fn().mockResolvedValue({});
vi.mock('../services/api', () => ({
    getCapital: (...args: unknown[]) => mockGetCapital(...args),
    addManualCashFlowWindow: (...args: unknown[]) => mockAdd(...args),
    editManualCashFlowWindow: (...args: unknown[]) => mockEdit(...args),
    deleteManualCashFlowWindow: (...args: unknown[]) => mockDelete(...args),
}));

const baseCapitalData: CapitalPageData = {
    account_capital: {
        basis: { amount: 1000, currency: 'USDT', effective_at: '2026-09-01T00:00:00Z', history_scope: 'since_baseline' },
        current_equity: 1200,
        observed_at: '2026-09-13T00:00:00Z',
        equity_history: [{ timestamp: '2026-09-13T00:00:00Z', equity: 1200, adjusted_equity: 1200, drawdown_pct: 2.5 }],
        metrics: { profit_on_baseline_pct: 20, max_drawdown_pct: 5, from: '2026-09-01T00:00:00Z', drawdown_from: '2026-09-01T00:00:00Z', to: '2026-09-13T00:00:00Z' },
        cashflows: {
            availability: 'available',
            entries: [
                { event_id: 'venue-1', kind: 'deposit', amount: 100, asset: 'USDT', event_time: '2026-09-02T00:00:00Z' },
                { event_id: 'manual:1:0', kind: 'withdrawal', amount: 30, asset: 'USDT', event_time: '2026-09-05T00:00:00Z' },
            ],
        },
    },
    manual_cash_flow_windows: [
        {
            id: 1,
            observed_from: '2026-09-04T00:00:00Z',
            observed_to: '2026-09-06T00:00:00Z',
            note: 'reconciled from statement',
            flows: [{ kind: 'withdrawal', amount: 30, asset: 'USDT', event_time: '2026-09-05T00:00:00Z' }],
            created_at: '2026-09-13T00:00:00Z',
            updated_at: '2026-09-13T00:00:00Z',
        },
    ],
};

function renderCapital() {
    return render(
        <MemoryRouter initialEntries={['/capital/conn-1']}>
            <Routes>
                <Route path="/capital/:connectionId" element={<Capital />} />
            </Routes>
        </MemoryRouter>
    );
}

beforeEach(() => {
    vi.clearAllMocks();
    mockGetCapital.mockResolvedValue(baseCapitalData);
});

it('shows account return metrics and the merged cash-flow history with source badges', async () => {
    renderCapital();
    expect(await screen.findByText('Account return')).toBeInTheDocument();
    expect(screen.getByText('20.00%')).toBeInTheDocument();
    expect(screen.getByText('+100.00 USDT')).toBeInTheDocument();
    expect(screen.getByText('-30.00 USDT')).toBeInTheDocument();
    expect(screen.getByText('auto')).toBeInTheDocument();
    expect(screen.getByText('manual')).toBeInTheDocument();
});

it('shows an explicit empty state when no account capital has been observed', async () => {
    mockGetCapital.mockResolvedValue({ account_capital: null, manual_cash_flow_windows: [] });
    renderCapital();
    expect(await screen.findByText(/No account capital has been observed/)).toBeInTheDocument();
    expect(screen.getByText(/No manual windows recorded/)).toBeInTheDocument();
});

it('populates the form from an existing window and submits a revision', async () => {
    renderCapital();
    await screen.findByText(/reconciled from statement/);
    await userEvent.click(screen.getByRole('button', { name: 'Edit window 1' }));

    expect(screen.getByLabelText('Note (optional)')).toHaveValue('reconciled from statement');
    fireEvent.change(screen.getByLabelText('Flow 1 amount'), { target: { value: '45' } });

    await userEvent.click(screen.getByRole('button', { name: 'Save changes' }));

    await waitFor(() => expect(mockEdit).toHaveBeenCalledTimes(1));
    const [, windowId, window] = mockEdit.mock.calls[0];
    expect(windowId).toBe(1);
    expect(window.flows).toHaveLength(1);
    expect(window.flows[0].amount).toBe(45);
    expect(window.note).toBe('reconciled from statement');
    // The window's own bounds and the untouched flow's time were only
    // displayed for editing, not changed -- they must round-trip exactly
    // regardless of the browser's local timezone, or every edit silently
    // drifts the stored instant.
    const original = baseCapitalData.manual_cash_flow_windows[0];
    expect(window.observed_from).toBe(new Date(original.observed_from).toISOString());
    expect(window.observed_to).toBe(new Date(original.observed_to).toISOString());
    expect(window.flows[0].event_time).toBe(new Date(original.flows[0].event_time).toISOString());
});

it('adds a manual cash-flow window with no flows to attest a quiet period', async () => {
    renderCapital();
    await screen.findByText('Account return');
    await userEvent.click(screen.getByRole('button', { name: /Add window/ }));

    fireEvent.change(screen.getByLabelText('From'), { target: { value: '2026-09-10T00:00' } });
    fireEvent.change(screen.getByLabelText('To'), { target: { value: '2026-09-11T00:00' } });
    fireEvent.change(screen.getByLabelText('Flow 1 amount'), { target: { value: '' } });

    await userEvent.click(screen.getByRole('button', { name: 'Add window' }));

    await waitFor(() => expect(mockAdd).toHaveBeenCalledTimes(1));
    const [, window] = mockAdd.mock.calls[0];
    // `datetime-local` has no timezone of its own; the component reads it in
    // the browser's local zone, same as `new Date(...)` here.
    expect(window.observed_from).toBe(new Date('2026-09-10T00:00').toISOString());
    expect(window.observed_to).toBe(new Date('2026-09-11T00:00').toISOString());
    expect(window.flows).toEqual([]);
});

it('rejects a submission with only one end of the window filled in', async () => {
    renderCapital();
    await screen.findByText('Account return');
    await userEvent.click(screen.getByRole('button', { name: /Add window/ }));

    fireEvent.change(screen.getByLabelText('From'), { target: { value: '2026-09-10T00:00' } });
    await userEvent.click(screen.getByRole('button', { name: 'Add window' }));

    expect(await screen.findByText('Start and end are required.')).toBeInTheDocument();
    expect(mockAdd).not.toHaveBeenCalled();
});

it('deletes a manual window', async () => {
    renderCapital();
    await screen.findByText(/reconciled from statement/);
    await userEvent.click(screen.getByRole('button', { name: 'Delete window 1' }));
    await waitFor(() => expect(mockDelete).toHaveBeenCalledWith(expect.objectContaining({ id: 'conn-1' }), 1));
});
