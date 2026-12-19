import { useState } from 'react';
import { NavLink, useLocation, useNavigate } from 'react-router-dom';
import { DashboardView } from '../pages/DashboardView';
import { BotPreview } from './BotPreview';
import { ComponentSamples } from './ComponentSamples';
import { ManualPreview } from './ManualPreview';
import {
    CapitalPreview, ConnectionPreview, LogsPreview, PerformancePreview, StrategyPreview, UniversePreview,
} from './ScreenPreviews';
import { dashboardExamples, mockConnection, previewScreens, scenarioLabels, scenarios, type Scenario } from './fixtures';

const navClass = 'rounded-lg px-3 py-1.5 text-sm text-gray-400 hover:bg-surface-overlay aria-[current=page]:bg-blue-600 aria-[current=page]:text-white';

export function ConsolePreview({ scenario }: { scenario: Scenario }) {
    const { pathname } = useLocation();
    const screen = previewScreens.find(item => item.path.split('?')[0] === pathname) ?? previewScreens[0];

    return (
        <main className="min-h-screen bg-surface-base text-white">
            <header className="border-b border-border-subtle bg-surface px-4 py-4 sm:px-8">
                <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3">
                    <h1 className="font-semibold">Console preview · Synthetic data</h1>
                    <nav aria-label="Preview states" className="flex flex-wrap gap-2">
                        {scenarios.map(state => (
                            <a key={state} href={`?screen=${screen.id}&state=${state}`} aria-current={state === scenario ? 'page' : undefined} className={navClass}>
                                {scenarioLabels[state]}
                            </a>
                        ))}
                    </nav>
                    <nav aria-label="Preview screens" className="flex w-full flex-wrap gap-2">
                        {previewScreens.map(item => (
                            <NavLink key={item.id} to={item.path} end className={navClass}>{item.label}</NavLink>
                        ))}
                    </nav>
                </div>
            </header>
            <Screen key={screen.id} screen={screen.id} scenario={scenario} />
        </main>
    );
}

function Screen({ screen, scenario }: { screen: typeof previewScreens[number]['id']; scenario: Scenario }) {
    const [feedback, setFeedback] = useState('');
    let view;
    switch (screen) {
        case 'connection': view = <ConnectionPreview scenario={scenario} />; break;
        case 'bot': view = <BotPreview scenario={scenario} report={setFeedback} />; break;
        case 'performance': view = <PerformancePreview scenario={scenario} />; break;
        case 'capital': view = <CapitalPreview scenario={scenario} />; break;
        case 'strategy': view = <StrategyPreview scenario={scenario} />; break;
        case 'universe': view = <UniversePreview scenario={scenario} report={setFeedback} />; break;
        case 'logs': view = <LogsPreview scenario={scenario} />; break;
        case 'manual': view = <ManualPreview scenario={scenario} report={setFeedback} />; break;
        default: view = <DashboardPreview scenario={scenario} report={setFeedback} />;
    }
    const workspace = screen === 'bot' || screen === 'manual';
    return (
        <>
            <div className="overflow-x-auto">
                {workspace ? <div className="h-[calc(100vh-8rem)] min-h-[680px] min-w-[1024px]">{view}</div> : view}
            </div>
            {feedback && <p role="status" className="mx-auto max-w-7xl px-4 text-sm text-gray-400 sm:px-8">{feedback}</p>}
            {screen === 'dashboard' && <ComponentSamples scenario={scenario} />}
        </>
    );
}

function DashboardPreview({ scenario, report }: { scenario: Scenario; report: (message: string) => void }) {
    const navigate = useNavigate();
    const example = dashboardExamples[scenario];
    const [connections, setConnections] = useState(example.sortedConnections);
    return (
        <DashboardView
            {...example}
            sortedConnections={connections}
            onAdd={() => {
                setConnections(items => items.some(item => item.id === mockConnection.id) ? items : [...items, mockConnection]);
                report('Demo connection added for this page');
            }}
            onRefresh={() => { setConnections(example.sortedConnections); report('Sample state restored'); }}
            onRemove={id => setConnections(items => items.filter(item => item.id !== id))}
            onRename={(id, name) => setConnections(items => items.map(item => item.id === id ? { ...item, name } : item))}
            onReorder={ids => setConnections(items => ids.flatMap(id => items.filter(item => item.id === id)))}
            navigate={path => {
                if (previewScreens.some(screen => screen.path === path)) navigate(path);
                else report(`Sample navigation: ${path}`);
            }}
        />
    );
}
