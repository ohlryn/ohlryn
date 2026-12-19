import { useState } from 'react';
import { BotCard } from '../components/BotCard';
import { ActionButton } from '../components/ui/ActionButton';
import { Badge } from '../components/ui/Badge';
import { Card } from '../components/ui/Card';
import { ErrorNotice } from '../components/ui/ErrorNotice';
import { RefreshButton } from '../components/ui/RefreshButton';
import { StatusDot } from '../components/ui/StatusDot';
import { TextInput } from '../components/ui/TextInput';
import { dashboardExamples, scenarioLabels, type Scenario } from './fixtures';

export function ComponentSamples({ scenario }: { scenario: Scenario }) {
    const [name, setName] = useState(scenario === 'empty' ? '' : 'Sample');
    const [feedback, setFeedback] = useState('');
    const loading = scenario === 'loading';

    return (
        <section aria-labelledby="samples-heading" className="mx-auto max-w-7xl space-y-4 p-4 sm:p-8">
            <h2 id="samples-heading" className="text-xl font-bold">Component samples</h2>
            <div className="grid gap-3 md:grid-cols-2">
                <Card variant={scenario === 'error' ? 'error' : scenario === 'empty' ? 'empty' : 'default'} className="min-w-0 space-y-4 p-5">
                    <div className="flex items-center gap-2">
                        <StatusDot active={scenario === 'normal'} />
                        <Badge tone={scenario === 'error' ? 'red' : scenario === 'normal' ? 'green' : 'amber'} className="px-2">
                            {scenarioLabels[scenario]}
                        </Badge>
                    </div>
                    {scenario === 'error' && <ErrorNotice>Sample server unavailable</ErrorNotice>}
                    <label className="block space-y-1 text-sm text-gray-400">
                        <span>Sample name</span>
                        <TextInput elevated value={name} placeholder="Enter a name" disabled={loading} onChange={event => setName(event.target.value)} />
                    </label>
                    <div className="flex items-center gap-2">
                        <ActionButton variant="primary" disabled={loading} className="rounded-lg px-4 py-2 text-sm" onClick={() => setFeedback(name ? `Sample saved: ${name}` : 'Enter a sample name')}>
                            {loading ? 'Saving…' : 'Save sample'}
                        </ActionButton>
                        <RefreshButton loading={loading} onClick={() => { setName(''); setFeedback('Sample reset'); }} />
                    </div>
                    <p role="status" className="text-sm text-gray-400">{feedback}</p>
                </Card>
                {scenario === 'normal' && <BotCard bot={dashboardExamples.normal.bots[0]} />}
            </div>
        </section>
    );
}
