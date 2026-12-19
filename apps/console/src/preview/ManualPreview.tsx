import { useState } from 'react';
import { ManualTradingStatus } from '../manual/ManualTradingStatus';
import { ManualTradingView, type ManualTradingViewProps } from '../manual/ManualTradingView';
import type { TicketState } from '../manual/model';
import { sampleBot, sampleConnection, sampleError, sampleVenue, type Scenario } from './fixtures';
import { candles, emptyManual, manual, manualChartCapabilities, manualChartPage, quote } from './screenFixtures';

const idle = () => {};
const noFailure = async () => null;

export function ManualPreview({ scenario, report }: { scenario: Scenario; report: (message: string) => void }) {
    const normal = scenario === 'normal';
    const [instrument, select] = useState(normal ? sampleBot.pair : '');
    const [tab, setTab] = useState<ManualTradingViewProps['tab']>('positions');
    const [timeframe, setTimeframe] = useState('15m');
    const [settings, saveSettings] = useState<ManualTradingViewProps['settings']>([]);
    const [clickMode, setClickMode] = useState<ManualTradingViewProps['clickMode']>(null);
    const [entryPick, setEntryPick] = useState<ManualTradingViewProps['entryPick']>(null);
    const [ticket, setTicket] = useState<TicketState>({
        side: null, orderType: 'limit', price: '', size: '', unit: 'base', leverage: 2, tpsl: false, levels: [],
    });
    const [showHistory, setShowHistory] = useState(false);
    const [watchlist, setWatchlist] = useState(normal ? manual.watchlist ?? [] : []);
    if (scenario === 'error' || scenario === 'loading') {
        return <ManualTradingStatus unavailable={scenario === 'error' ? sampleError : null} />;
    }
    const section = { ...(normal ? manual : emptyManual), watchlist };
    const selectedQuote = instrument ? quote : null;
    const sampleCandles = instrument ? candles : [];
    const notice = () => report('Sample command recorded for this page');

    return <ManualTradingView
        connection={sampleConnection}
        section={section}
        instrument={instrument}
        select={select}
        search={async (_connection, query) => sampleBot.pair.toLowerCase().includes(query.trim().toLowerCase())
            ? [{ instrument_id: sampleBot.pair, strategy_id: null, strategy_leverage: null,
                held: false, watched: watchlist.includes(sampleBot.pair) }] : []}
        readHistory={async () => []}
        readOrders={async () => ({ status: 'not-recorded', orders: [], next_cursor: null })}
        readQuote={async () => quote}
        readRisk={async () => []}
        commands={{ sending: () => false, failure: () => null, failures: () => [], clear: idle }}
        watch={(symbol, watched) => setWatchlist(list => watched ? [...new Set([...list, symbol])] : list.filter(item => item !== symbol))}
        cancelById={notice} reduce={noFailure} close={noFailure} release={noFailure} adopt={notice}
        cancelOrder={notice} cancelExternal={notice}
        tab={tab} setTab={setTab}
        chartData={{ key: instrument, mode: 'ready', capabilities: manualChartCapabilities, candles: sampleCandles,
            page: instrument ? manualChartPage : null, loadingMore: false, historyPaused: false, error: null, loadMore: async () => {}, retry: idle }}
        timeframe={timeframe} setTimeframe={setTimeframe} settings={settings} saveSettings={saveSettings}
        indicators={{ calculation: null, loading: false, error: null }}
        fills={{ key: instrument, page: null, enabled: showHistory, loading: false, error: null, retry: idle,
            toggle: () => setShowHistory(show => !show) }}
        quote={selectedQuote} holding={null} venue={sampleVenue} fundingLeft={null}
        entryPick={entryPick} setEntryPick={setEntryPick} clickMode={clickMode} setClickMode={setClickMode}
        chartKey={instrument + timeframe} chartWindow={idle} candles={sampleCandles} candleSeconds={900}
        orders={[]} ticket={ticket} setTicket={setTicket} requestLevel={idle}
        changeExit={async () => false} cancelExit={notice} closeFromChart={notice}
        replaceOrder={async () => ({ ok: false, cancelled: false, reason: 'Sample order' })}
        toast={{ element: null }} precision={() => 2} saveLevels={noFailure}
        confirm={{ element: null }} adoptToStrategy={async () => notice()}
        wallet={section.account?.wallet ?? null} available={section.account?.available ?? null}
        unrealized={section.account?.unrealized_pnl ?? null}
        blocks={[]} place={async () => notice()}
        levelEdit={null} estimateLevel={() => ({ side: null, quantity: null, pnl: null })}
        saveLevel={noFailure} setLevelEdit={idle} cancelReview={null} setCancelReview={idle}
    />;
}
