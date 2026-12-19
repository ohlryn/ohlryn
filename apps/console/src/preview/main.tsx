import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import '../index.css';
import { ConsolePreview } from './ConsolePreview';
import { scenarios } from './fixtures';

const requested = new URLSearchParams(window.location.search).get('state');
const scenario = scenarios.find(state => state === requested) ?? 'normal';

createRoot(document.getElementById('root')!).render(
    <StrictMode>
        <ConsolePreview scenario={scenario} />
    </StrictMode>,
);
