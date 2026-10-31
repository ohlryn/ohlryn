import type { OrderOrigin } from '../types';

export const originLabel = (origin?: string): string => ({
    manual_tab: 'Manual tab', venue_external: 'Exchange external',
    venue_system: 'Exchange system', unknown: 'Unknown',
}[origin ?? 'unknown'] ?? 'Unknown');

export const originDetailLabel = (detail?: string): string => ({
    binance_app_web: 'Binance app (web)',
    binance_app_ios: 'Binance app (iOS)',
    binance_app_android: 'Binance app (Android)',
    api_other: 'Other API',
    bybit_create_by_user: 'Bybit user order',
    unknown: 'Unknown',
}[detail ?? 'unknown'] ?? detail?.replaceAll('_', ' ') ?? 'Unknown');

export const originSummary = (origins?: OrderOrigin[]): string => {
    const unique = [...new Set(origins?.length ? origins : ['unknown'])];
    return `${unique.length > 1 ? 'Mixed · ' : ''}${unique.map(originLabel).join(' / ')}`;
};
