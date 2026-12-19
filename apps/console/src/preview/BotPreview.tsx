import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { BotDetailView, type BotDetailViewProps } from '../pages/BotDetailView';
import { dashboardExamples, sampleBalance, sampleBot, sampleConnection, sampleError, sampleTimestamp, sampleVenue, type Scenario } from './fixtures';
import { botDetail, candles, gridOrder, position, risk } from './screenFixtures';

export function BotPreview({ scenario, report }: { scenario: Scenario; report: (message: string) => void }) {
    const navigate = useNavigate();
    const [activeTab, setActiveTab] = useState<BotDetailViewProps['activeTab']>('positions');
    const [tradeOrigin, setTradeOrigin] = useState<BotDetailViewProps['tradeOrigin']>('all');
    const [chartPopover, setChartPopover] = useState<BotDetailViewProps['chartPopover']>(null);
    const [selectedTrade, setSelectedTrade] = useState<BotDetailViewProps['selectedTrade']>(null);
    const [blockModal, setBlockModal] = useState(false);
    const [referenceMode, setReferenceMode] = useState<BotDetailViewProps['referenceMode']>('none');
    const [diffOnly, setDiffOnly] = useState(false);
    const normal = scenario === 'normal';
    const loaded = normal || scenario === 'empty';
    const status = loaded ? { pending: false, lastSuccess: sampleTimestamp }
        : { pending: scenario === 'loading', error: scenario === 'error' ? sampleError : undefined };
    const positions = normal ? [position] : [];
    const gridOrders = normal ? [gridOrder] : [];
    const command = async () => { report('Sample command recorded for this page'); };
    const order = async () => { await command(); return true; };
    const sampleAction = () => { void command(); };

    return <BotDetailView
        venue={sampleVenue}
        selectedBotDetail={loaded ? (normal ? botDetail : { ...botDetail, position: null, grid_orders: [] }) : null}
        connectionId={sampleConnection.id}
        connectionBots={loaded ? [sampleBot] : []}
        pair={sampleBot.pair}
        configName={sampleBot.config_name}
        selectedConfig={sampleBot.config_name}
        connStatus={dashboardExamples[scenario].connectionStatuses.sample}
        isDisconnected={scenario === 'error'}
        startBot={command} stopBot={command} starting={false} stopping={false} commands={{}}
        streamStatuses={[]} expandedStream={null} setExpandedStream={() => {}}
        sensors={[]} handleDragEnd={() => {}} navigate={navigate}
        cancelPairOrders={command} cancellingPairOrders={false} cancelOrder={command}
        detailStatus={status} candlesStatus={status} hasBotCandles={normal} pairTradesQuery={status}
        balanceQuery={status} riskQuery={status} blocksQuery={status}
        globalPositions={positions} globalGridOrders={gridOrders} visibleGlobalTrades={[]}
        account={{
            ...(loaded ? { positions, gridOrders, trades: [] } : {}),
            queries: { positions: status, gridOrders: status, trades: status },
        }}
        entryBlocks={[]} liftBlock={sampleAction} blockCommand={null}
        riskStatus={normal ? risk : null}
        tradeOrigin={tradeOrigin} setTradeOrigin={setTradeOrigin} operatorTrades={[]}
        referenceMode={referenceMode} referenceTrades={[]} referenceAvailable={normal}
        handleReferenceModeChange={async mode => setReferenceMode(mode)}
        diffOnly={diffOnly} setDiffOnly={setDiffOnly}
        selectedBotCandles={normal ? candles : []} candlePrecision={2}
        livePrice={loaded ? sampleBot.current_price : null} isLoading={scenario === 'loading'}
        liveKline={null} chartTrades={[]} chartGridOrders={gridOrders}
        chartPopover={chartPopover} setChartPopover={setChartPopover}
        handleNearHistoryStart={() => {}}
        activeTab={activeTab} setActiveTab={setActiveTab}
        selectedGlobalPosition={normal ? position : null} leverageHere={normal ? position.leverage : null}
        manualEntry={order} manualAdd={order} manualReduce={order} closePosition={order}
        setBlockCommand={() => {}} blockModal={blockModal} setBlockModal={setBlockModal}
        closeAllPositions={command} accountBalance={normal ? sampleBalance : null}
        cancelGridOrders={command} tradesLimit={100} setTradesLimit={() => {}}
        saveBlock={() => { sampleAction(); setBlockModal(false); }}
        selectedTrade={selectedTrade} setSelectedTrade={setSelectedTrade}
    />;
}
