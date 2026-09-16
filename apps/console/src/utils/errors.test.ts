import { AxiosError, AxiosHeaders } from 'axios';
import { describe, expect, it } from 'vitest';
import { getApiErrorDetail, getErrorCode, getErrorMessage, getHttpStatus, isAbortError } from './errors';

describe('error helpers', () => {
    it('일반 Error의 메시지를 안전하게 반환한다', () => {
        expect(getErrorMessage(new Error('boom'), 'fallback')).toBe('boom');
        expect(getErrorMessage({ reason: 'unknown' }, 'fallback')).toBe('fallback');
    });

    it('Axios 오류의 code와 HTTP status를 추출한다', () => {
        const error = new AxiosError('unauthorized', 'ERR_BAD_RESPONSE', undefined, undefined, {
            data: {},
            status: 401,
            statusText: 'Unauthorized',
            headers: {},
            config: { headers: new AxiosHeaders() },
        });

        expect(getErrorCode(error)).toBe('ERR_BAD_RESPONSE');
        expect(getHttpStatus(error)).toBe(401);
    });

    it('API detail이 있으면 일반 오류 메시지보다 우선한다', () => {
        const error = new AxiosError('request failed', 'ERR_BAD_REQUEST', undefined, undefined, {
            data: { detail: 'invalid date range' },
            status: 400,
            statusText: 'Bad Request',
            headers: {},
            config: { headers: new AxiosHeaders() },
        });

        expect(getApiErrorDetail(error, 'fallback')).toBe('invalid date range');
    });

    it('브라우저 abort와 Axios cancel 오류를 모두 취소로 판별한다', () => {
        expect(isAbortError(new DOMException('aborted', 'AbortError'))).toBe(true);
        expect(isAbortError(new AxiosError('canceled', 'ERR_CANCELED'))).toBe(true);
        expect(isAbortError(new Error('network failed'))).toBe(false);
    });
});
