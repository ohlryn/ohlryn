import type { OrderOrigin } from '../types';

export const originLabel = (origin?: string): string => ({
    manual_tab: 'Manual tab', venue_external: 'Exchange external',
    venue_system: 'Exchange system', unknown: 'Unknown',
}[origin ?? 'unknown'] ?? 'Unknown');

export const originSummary = (origins?: OrderOrigin[]): string => {
    const unique = [...new Set(origins?.length ? origins : ['unknown'])];
    return `${unique.length > 1 ? 'Mixed · ' : ''}${unique.map(originLabel).join(' / ')}`;
};
