import { describe, expect, it } from 'vitest';

import { rejectBadBotUrl } from './botUrl';

describe('rejectBadBotUrl', () => {
    it('accepts a host with a scheme, with or without a port or path', () => {
        for (const url of [
            'http://127.0.0.1:8010',
            'https://bots.example.com',
            'http://localhost:8000/',
        ]) {
            expect(rejectBadBotUrl(url)).toBeNull();
        }
    });

    it('refuses a URL with no scheme', () => {
        // 이것이 실제로 났던 일이다. scheme 이 없으면 base URL 이 상대 경로가 되고,
        // 요청이 이 페이지의 origin 을 떠나지 않아 SPA 의 index.html 이 200 으로
        // 답한다. 등록은 성공한 것처럼 보이고 나중에 엉뚱한 곳에서 터진다.
        expect(rejectBadBotUrl('127.0.0.1:8010')).toMatch(/scheme/i);
    });

    it('refuses a scheme that is not http(s)', () => {
        expect(rejectBadBotUrl('ws://127.0.0.1:8010')).toMatch(/http/);
        expect(rejectBadBotUrl('file:///etc/passwd')).toMatch(/http/);
    });

    it('does not take credentials through the URL', () => {
        // 저장되는 곳이 다르다. URL 에 실으면 연결 목록에 평문으로 보이고,
        // 자격 증명 필드가 비어 있어 인증이 안 붙는다.
        expect(rejectBadBotUrl('http://user:pass@127.0.0.1:8010')).toMatch(/fields below/);
    });

    it('refuses a query or fragment', () => {
        expect(rejectBadBotUrl('http://127.0.0.1:8010?x=1')).toMatch(/query or fragment/);
        expect(rejectBadBotUrl('http://127.0.0.1:8010#x')).toMatch(/query or fragment/);
    });

    it('refuses an empty value', () => {
        expect(rejectBadBotUrl('   ')).toMatch(/Enter the bot URL/);
    });
});
