import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import '../index.css';
import { MemoryRouter } from 'react-router-dom';
import { ConsolePreview } from './ConsolePreview';
import { previewScreens, scenarios } from './fixtures';

const params = new URLSearchParams(window.location.search);
const scenario = scenarios.find(state => state === params.get('state')) ?? 'normal';
const screen = previewScreens.find(item => item.id === params.get('screen')) ?? previewScreens[0];

createRoot(document.getElementById('root')!).render(
    <StrictMode>
        <MemoryRouter initialEntries={[screen.path]}>
            <ConsolePreview scenario={scenario} />
        </MemoryRouter>
    </StrictMode>,
);
