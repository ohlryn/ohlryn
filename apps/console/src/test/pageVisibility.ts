import { afterEach } from 'vitest';

let state: DocumentVisibilityState = 'visible';
Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state });

afterEach(() => { state = 'visible'; });

/** Hides or shows the tab and fires the `visibilitychange` the browser would. */
export function setPageVisibility(next: DocumentVisibilityState): void {
    state = next;
    document.dispatchEvent(new Event('visibilitychange'));
}
