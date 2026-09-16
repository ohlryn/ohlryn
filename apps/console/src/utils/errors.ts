import axios from 'axios';

export function getErrorMessage(error: unknown, fallback: string): string {
    if (error instanceof Error && error.message) return error.message;
    if (typeof error === 'string' && error) return error;
    return fallback;
}

export function getErrorCode(error: unknown): string | undefined {
    if (axios.isAxiosError(error)) return error.code;
    if (typeof error !== 'object' || error === null || !('code' in error)) return undefined;
    return typeof error.code === 'string' ? error.code : undefined;
}

export function getHttpStatus(error: unknown): number | undefined {
    return axios.isAxiosError(error) ? error.response?.status : undefined;
}

export function getApiErrorDetail(error: unknown, fallback: string): string {
    if (axios.isAxiosError<{ detail?: unknown }>(error)) {
        const detail = error.response?.data?.detail;
        if (typeof detail === 'string' && detail) return detail;
    }
    return getErrorMessage(error, fallback);
}

export function isAbortError(error: unknown): boolean {
    if (getErrorCode(error) === 'ERR_CANCELED') return true;
    return error instanceof Error && (error.name === 'AbortError' || error.name === 'CanceledError');
}
