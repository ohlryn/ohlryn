import { useState } from 'react';
import { DashboardView } from '../pages/DashboardView';
import { ComponentSamples } from './ComponentSamples';
import { dashboardExamples, mockConnection, scenarioLabels, scenarios, type Scenario } from './fixtures';

export function ConsolePreview({ scenario }: { scenario: Scenario }) {
    const example = dashboardExamples[scenario];
    const [connections, setConnections] = useState(example.sortedConnections);
    const [feedback, setFeedback] = useState('');

    return (
        <main className="min-h-screen bg-surface-base text-white">
            <header className="border-b border-border-subtle bg-surface px-4 py-4 sm:px-8">
                <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3">
                    <h1 className="font-semibold">Console preview · Synthetic data</h1>
                    <nav aria-label="Preview states" className="flex flex-wrap gap-2">
                        {scenarios.map(state => (
                            <a key={state} href={`?state=${state}`} aria-current={state === scenario ? 'page' : undefined} className="rounded-lg px-3 py-1.5 text-sm text-gray-400 hover:bg-surface-overlay aria-[current=page]:bg-blue-600 aria-[current=page]:text-white">
                                {scenarioLabels[state]}
                            </a>
                        ))}
                    </nav>
                </div>
            </header>
            <div className="overflow-x-auto">
                <DashboardView
                    {...example}
                    sortedConnections={connections}
                    onAdd={() => {
                        setConnections(items => items.some(item => item.id === mockConnection.id) ? items : [...items, mockConnection]);
                        setFeedback('Demo connection added for this page');
                    }}
                    onRefresh={() => { setConnections(example.sortedConnections); setFeedback('Sample state restored'); }}
                    onRemove={id => setConnections(items => items.filter(item => item.id !== id))}
                    onRename={(id, name) => setConnections(items => items.map(item => item.id === id ? { ...item, name } : item))}
                    onReorder={ids => setConnections(items => ids.flatMap(id => items.filter(item => item.id === id)))}
                    navigate={path => setFeedback(`Sample navigation: ${path}`)}
                />
            </div>
            <p role="status" className="mx-auto max-w-7xl px-4 text-sm text-gray-400 sm:px-8">{feedback}</p>
            <ComponentSamples scenario={scenario} />
        </main>
    );
}
