import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it } from 'vitest';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { Navbar } from './Navbar';
import { useBotStore, type BotStatusWithConnection } from '../store/botStore';
import { useConnectionStore } from '../store/connectionStore';

const originalBots = useBotStore.getState();
const originalConnections = useConnectionStore.getState();

afterEach(() => {
    useBotStore.setState(originalBots, true);
    useConnectionStore.setState(originalConnections, true);
});

const LocationEcho = () => {
    const location = useLocation();
    return <div data-testid="location">{location.pathname}{location.search}</div>;
};

it('includes the strategy when Bots navigation opens a shared pair', () => {
    useConnectionStore.setState({
        connections: [{ id: 'conn-1', name: 'redacted_7a6a475244eadee5', url: 'http://localhost:8010' }],
    });
    useBotStore.setState({
        bots: [{
            connectionId: 'conn-1',
            connectionName: 'redacted_7a6a475244eadee5',
            pair: 'BTC/USDT:USDT',
            config_name: 'redacted_cc879578b623a5ff',
            strategy_name: 'Breakout',
            is_running: true,
        } as BotStatusWithConnection],
    });

    render(
        <MemoryRouter initialEntries={['/performance/conn-1']}>
            <Navbar />
            <LocationEcho />
        </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Bots' }));
    expect(screen.getByTestId('location')).toHaveTextContent(
        '/bot/conn-1/BTC%2FUSDT%3AUSDT?config=redacted_cc879578b623a5ff',
    );
});

it('opens the connection list while its bots are still loading', () => {
    useConnectionStore.setState({
        connections: [{ id: 'conn-1', name: 'redacted_7a6a475244eadee5', url: 'http://localhost:8010' }],
    });
    useBotStore.setState({ bots: [] });

    render(
        <MemoryRouter initialEntries={['/performance/conn-1']}>
            <Navbar />
            <LocationEcho />
        </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Bots' }));
    expect(screen.getByTestId('location')).toHaveTextContent('/bots/conn-1');
});
