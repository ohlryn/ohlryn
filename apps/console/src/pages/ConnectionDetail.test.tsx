import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { ConnectionDetail } from './ConnectionDetail';
import { useBotStore, type BotStatusWithConnection } from '../store/botStore';
import { useConnectionStore } from '../store/connectionStore';

// The venue facts the screen asks for once; the rest of the API stays real.
vi.mock('../services/api', async importOriginal => ({
    ...(await importOriginal<typeof import('../services/api')>()),
    getVenue: vi.fn().mockResolvedValue({ currency: 'USDT', cash_account: false }),
}));

const originalBots = useBotStore.getState();
const originalConnections = useConnectionStore.getState();

const bot = {
    connectionId: 'conn-1',
    connectionName: 'redacted_7a6a475244eadee5',
    pair: 'BTC/USDT:USDT',
    config_name: 'redacted_cc879578b623a5ff',
    strategy_name: 'redacted_0b2c96d62aa1ed5d',
    exchange: 'binance',
    timeframe: '15m',
    is_running: true,
    current_price: null,
    last_updated: null,
} as BotStatusWithConnection;

const LocationEcho = () => {
    const location = useLocation();
    return <div data-testid="location">{location.pathname}{location.search}</div>;
};

afterEach(() => {
    useBotStore.setState(originalBots, true);
    useConnectionStore.setState(originalConnections, true);
});

describe('ConnectionDetail', () => {
    it('loads bots when opened directly after a page refresh', async () => {
        useConnectionStore.setState({
            connections: [{ id: 'conn-1', name: 'redacted_7a6a475244eadee5', url: 'http://localhost:8010' }],
        });
        const fetchBots = vi.fn(async () => {
            useBotStore.setState({ bots: [bot] });
        });
        useBotStore.setState({ bots: [], fetchBots });

        render(
            <MemoryRouter initialEntries={['/bots/conn-1']}>
                <Routes>
                    <Route path="/bots/:connectionId" element={<ConnectionDetail />} />
                </Routes>
            </MemoryRouter>,
        );

        expect(await screen.findByText('redacted_cc879578b623a5ff')).toBeInTheDocument();
        expect(fetchBots).toHaveBeenCalledOnce();
    });

    it('loads the selected connection even when another connection already has bots', async () => {
        useConnectionStore.setState({
            connections: [{ id: 'conn-1', name: 'redacted_7a6a475244eadee5', url: 'http://localhost:8010' }],
        });
        const fetchBots = vi.fn(async () => {
            useBotStore.setState({ bots: [bot] });
        });
        useBotStore.setState({
            bots: [{ ...bot, connectionId: 'conn-2', connectionName: 'redacted_ca6833242f8292e4' }],
            connectionStatuses: {},
            fetchBots,
        });

        render(
            <MemoryRouter initialEntries={['/bots/conn-1']}>
                <Routes>
                    <Route path="/bots/:connectionId" element={<ConnectionDetail />} />
                </Routes>
            </MemoryRouter>,
        );

        expect(await screen.findByText('redacted_cc879578b623a5ff')).toBeInTheDocument();
        expect(fetchBots).toHaveBeenCalledOnce();
    });

    it('opens the selected strategy when two bots share a pair', () => {
        useConnectionStore.setState({
            connections: [{ id: 'conn-1', name: 'redacted_7a6a475244eadee5', url: 'http://localhost:8010' }],
        });
        useBotStore.setState({
            bots: [bot, { ...bot, config_name: 'redacted_5ce9663a95ea5cec' }],
            connectionStatuses: { 'conn-1': { status: 'connected' } },
        });

        render(
            <MemoryRouter initialEntries={['/bots/conn-1']}>
                <Routes>
                    <Route path="/bots/:connectionId" element={<ConnectionDetail />} />
                    <Route path="/bot/:connectionId/:pair" element={<LocationEcho />} />
                </Routes>
            </MemoryRouter>,
        );

        fireEvent.click(screen.getByText('redacted_5ce9663a95ea5cec'));
        expect(screen.getByTestId('location')).toHaveTextContent(
            '/bot/conn-1/BTC%2FUSDT%3AUSDT?config=redacted_5ce9663a95ea5cec',
        );
    });
});
