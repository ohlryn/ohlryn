import { useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { UniverseContent } from '../components/UniverseContent';
import { CapitalView } from '../pages/CapitalView';
import { ConnectionDetailView } from '../pages/ConnectionDetailView';
import { LogsView, type LogsViewProps } from '../pages/LogsView';
import { PerformanceView } from '../pages/PerformanceView';
import { StrategyView, type StrategyViewProps } from '../pages/StrategyView';
import { UniversePageView } from '../pages/UniversePageView';
import type { ManualCashFlowWindow } from '../types';
import type { ManualCashFlowWindowInput } from '../services/api';
import { dashboardExamples, sampleConnection, sampleError, sampleTime, sampleVenue, type Scenario } from './fixtures';
import { accountCapital, emptyPerformance, performance, risk, strategy, universe } from './screenFixtures';

type Props = { scenario: Scenario };
const idle = () => {};

export function ConnectionPreview({ scenario }: Props) {
    const navigate = useNavigate();
    const example = dashboardExamples[scenario];
    return <ConnectionDetailView
        connection={sampleConnection}
        connectionId={sampleConnection.id}
        connectionStatuses={example.connectionStatuses}
        accountSummaries={example.accountSummaries}
        connectionBots={example.bots}
        navigate={navigate}
        unit={sampleVenue.unit}
        isLoading={example.isLoading}
        fetchBots={idle}
    />;
}

export function PerformancePreview({ scenario }: Props) {
    const [selectedPairs, setSelectedPairs] = useState<string[]>([]);
    const [selectedStrategies, setSelectedStrategies] = useState<string[]>([]);
    const [showReconciliation, setShowReconciliation] = useState(false);
    return <PerformanceView connection={sampleConnection} venue={sampleVenue}
        data={scenario === 'normal' ? performance : scenario === 'empty' ? emptyPerformance : null}
        isLoading={scenario === 'loading'} error={scenario === 'error' ? sampleError : null}
        riskStatuses={scenario === 'normal' ? [risk] : []}
        selectedPairs={selectedPairs} setSelectedPairs={setSelectedPairs}
        selectedStrategies={selectedStrategies} setSelectedStrategies={setSelectedStrategies}
        showReconciliation={showReconciliation} setShowReconciliation={setShowReconciliation}
        reconcileStatus={showReconciliation ? {
            last_success: sampleTime, failure_count: 0, last_error: null, orphan_funding_events: 0,
            pending_reconciles: 0, unavailable_reconciles: 0, unmatched_events: 0,
        } : null}
        fetchData={idle} fetchReconcileStatus={idle}
    />;
}

export function CapitalPreview({ scenario }: Props) {
    const [windows, setWindows] = useState<ManualCashFlowWindow[]>([]);
    const [error, setError] = useState(scenario === 'error' ? sampleError : null);
    const nextId = useRef(1);
    const saveWindow = async (id: number | null, window: ManualCashFlowWindowInput) => {
        const row: ManualCashFlowWindow = {
            ...window, id: id ?? nextId.current++, note: window.note ?? null,
            created_at: sampleTime, updated_at: sampleTime,
        };
        setWindows(previous => id === null ? [...previous, row] : previous.map(item => item.id === id ? row : item));
    };
    return <CapitalView connection={sampleConnection} unit={sampleVenue.unit}
        data={scenario === 'normal' || scenario === 'empty' ? {
            account_capital: scenario === 'normal' ? accountCapital : null,
            manual_cash_flow_windows: windows,
        } : null}
        isLoading={scenario === 'loading'} error={error} setError={setError}
        refresh={async () => setError(scenario === 'error' ? sampleError : null)}
        saveWindow={saveWindow}
        deleteWindow={async id => setWindows(previous => previous.filter(window => window.id !== id))}
    />;
}

export function StrategyPreview({ scenario }: Props) {
    const [activeTab, setActiveTab] = useState(0);
    const [activeSection, setActiveSection] = useState<StrategyViewProps['activeSection']>('config');
    return <StrategyView connection={sampleConnection} strategies={scenario === 'normal' ? [strategy] : []}
        activeTab={activeTab} setActiveTab={setActiveTab} activeSection={activeSection} setActiveSection={setActiveSection}
        isLoading={scenario === 'loading'} error={scenario === 'error' ? sampleError : null}
    />;
}

export function LogsPreview({ scenario }: Props) {
    const [level, setLevel] = useState<LogsViewProps['level']>('ALL');
    const containerRef = useRef<HTMLDivElement>(null);
    const entries = [
        ['INFO', 'Sample strategy ready'],
        ['WARNING', 'Sample quote delayed'],
    ];
    return <LogsView connection={sampleConnection} fileName={scenario === 'normal' ? 'sample.log' : ''}
        fetchInitial={idle} isLoading={scenario === 'loading'} error={scenario === 'error' ? sampleError : null}
        level={level} setLevel={setLevel}
        lines={scenario === 'normal' ? entries.filter(([severity]) => level === 'ALL' || level === severity)
            .map(([severity, message]) => `[${severity}] ${message}`) : []}
        autoScroll follow={idle} handleScroll={idle} containerRef={containerRef}
    />;
}

export function UniversePreview({ scenario, report }: Props & { report: (message: string) => void }) {
    const navigate = useNavigate();
    const loaded = scenario === 'normal' || scenario === 'empty';
    const data = scenario === 'normal' ? universe
        : loaded ? { ...universe, entries: [], cached_pairs: 0, open_positions: 0 } : null;
    return <UniversePageView connection={sampleConnection} navigate={navigate}>
        <UniverseContent data={data} loading={scenario === 'loading'}
            error={scenario === 'error' ? sampleError : null}
            setLoading={idle} setSelectedStrategy={idle} isBotRunning={scenario === 'normal'}
            resume={null} resumeRebalance={async () => report('Sample rebalance resumed')}
        />
        {/* The live screen omits an unavailable universe. Label that scenario in the preview. */}
        {scenario === 'error' && <p role="status" className="text-sm text-gray-500">{sampleError}</p>}
    </UniversePageView>;
}
