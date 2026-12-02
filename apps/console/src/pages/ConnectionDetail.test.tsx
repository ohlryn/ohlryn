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
    connectionName: 'demo-bot-east',
    pair: 'BTC/USDT:USDT',
    config_name: 'demo-trend',
    strategy_name: 'SyntheticTrendStrategy',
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
            connections: [{ id: 'conn-1', name: 'demo-bot-east', url: 'http://localhost:8010' }],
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

        expect(await screen.findByText('demo-trend')).toBeInTheDocument();
        expect(fetchBots).toHaveBeenCalledOnce();
    });

    it('loads the selected connection even when another connection already has bots', async () => {
        useConnectionStore.setState({
            connections: [{ id: 'conn-1', name: 'demo-bot-east', url: 'http://localhost:8010' }],
        });
        const fetchBots = vi.fn(async () => {
            useBotStore.setState({ bots: [bot] });
        });
        useBotStore.setState({
            bots: [{ ...bot, connectionId: 'conn-2', connectionName: 'demo-bot-west' }],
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

        expect(await screen.findByText('demo-trend')).toBeInTheDocument();
        expect(fetchBots).toHaveBeenCalledOnce();
    });

    it('opens the selected strategy when two bots share a pair', () => {
        useConnectionStore.setState({
            connections: [{ id: 'conn-1', name: 'demo-bot-east', url: 'http://localhost:8010' }],
        });
        useBotStore.setState({
            bots: [bot, { ...bot, config_name: 'demo-reversal' }],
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

        fireEvent.click(screen.getByText('demo-reversal'));
        expect(screen.getByTestId('location')).toHaveTextContent(
            '/bot/conn-1/BTC%2FUSDT%3AUSDT?config=demo-reversal',
        );
    });
});
