---
title: "차트 조회"
section: "실거래와 운영"
purpose: "차트 조회와 주문 명령은 분리되어 있습니다."
---

# Manual 차트 도구

Manual의 차트 조회는 주문 명령과 분리되어 있다. 기존 인증을 상속하는 선택적
console endpoint는 다음과 같다.

- `GET /api/v1/console/manual/chart/capabilities?instrument=…`
- `GET /api/v1/console/manual/chart/candles?instrument=…&timeframe=…&limit=300&before=…`
- `GET /api/v1/console/manual/chart/indicators?instrument=…&timeframe=…&start=…&end=…&specs=…`

시각은 UTC 초이며 `before`는 해당 시각을 포함하지 않는다. `has_more: false`는
거래소가 확인한 이력 경계다. `null`은 세션 공백 등을 포함한 불확실한 상태다.
빈 페이지가 세 번 이어지면 자동 조회를 멈추고 Retry를 표시하며, 실패한 요청은
cursor를 소비하지 않는다. 기존 최근봉 endpoint는 유지한다. capabilities가 404면
기존 차트를 계속 사용하면서 새 기능을 unavailable로 표시한다.

catalog에는 공개 `ohlryn.indicators` 함수 102개가 모두 포함된다. 파라미터 타입과
기본값은 canonical 선언을 따르고 enum과 개별 수치 범위를 검증한다. Fibonacci와
Pascal 가중 이동평균은 canonical float 가중치가 overflow하는 길이를 막기 위해
최대 길이가 더 작다. 설정은 connection + instrument별 로컬 상태이며 전략 설정과
독립적이다.

계산당 출력은 최대 5,000봉, 선행 seed는 최대 5,000봉이다. 거래소 페이지 10회,
instance 10개, 출력 100개로 제한한다. `calculation_origin`은 실제 seed 시작점을
뜻한다. 부족한 seed와 null/warming 출력은 명시적으로 표시한다. 누적·재귀 지표는
원점이 바뀌면 값이 달라질 수 있다. 재계산 응답은 revision 전체를 교체하며 이전과
새 지표 값을 이어 붙이지 않는다. Heikin Ashi는 별도 candle series를 사용하고,
OHLC 일부 출력만 고르면 선택한 canonical 값을 선으로 표시한다. 주문 가격·chip·mark
좌표는 실제 가격봉의 주 패널을 계속 사용한다.

조회는 64 keys / 64MiB 캐시를 공유한다. 크기는 실제 보유 Python object 기준이며
현재 열린 봉의 TTL은 2s, 닫힌 페이지는 60s다. 거래소 동시 조회는 2개, 계산 worker는
1개, 대기 중 공유 요청은 16개로 제한한다. scratch와 출력의 메모리 추정치가 256MiB를
넘으면 명시적 budget 오류를 반환한다. 15s 예산은 canonical 함수 호출 사이에
확인한다. 실행 중인 Python thread는 강제로 종료할 수 없으므로 취소하면 추가
페이지를 중단하고 결과를 버리되, 해당 worker가 끝날 때까지 계산 slot을 유지한다.
이는 애플리케이션 예산이며 process RSS나 엄격한 wall-clock 상한을 보장하지 않는다.

## 주문·체결 출처

Binance 외부 사용자 주문(일반 LIMIT/MARKET와 algo TP/SL)은 전송 coordinator에
관리 인수하지 않고 Manual 활동으로 추적한다. 전략 identity와 거래소 강제청산·ADL은
기존 owner를 유지한다. 실제 trade ID로 부분 체결과 순량 변화가 0인 왕복 거래까지
반영하며, 포지션 잔차만으로 체결을 만들지 않는다.

Manual API의 주문·체결 메타데이터는 `manual_tab`, `venue_external`,
`venue_system`, 기존 자료의 `unknown`을 구별한다. 보유의 `origins`가 혼합이면
화면에서도 혼합 출처로 표시한다. Manual 탭에서 외부 주문을 취소한 경로·시각·결과는
최초 출처와 별도 감사 기록이다. 차트 체결 상세와 종료 히스토리에도 체결별 출처가
남는다. 미확인 수수료는 0으로 확정하지 않는다.

활동 스냅샷은 최근 갱신 주문 관측 최대 200건이며 체결은 영속 원장에 남는다.
설정·저장된 종목, 현재 계좌·주문에서 관측한 종목, 스트림으로 받은 종목을 수집한다.
거래소 보존 기간과 완전한 부모·identity 증거가 백필의 한계다. 미확인 증거는
cursor를 유지하고 귀속 대기로 표시한다. 과거 계좌의 모든 거래 복구나 충돌하는
계좌 TP/SL의 진입 차단 해제를 뜻하지 않는다.

## 거래소·계정 없는 로컬 검증

별도 read-only fixture backend를 실행한다.

```sh
PYTHONPATH=. .venv/bin/python scripts/manual_chart_mock.py --port 19001
npm --prefix apps/console run dev -- --host 127.0.0.1 --port 15173 --strictPort
```

`http://127.0.0.1:15173` 콘솔에서 인증 정보 없이 `http://127.0.0.1:19001`을 등록한다.
backend는 결정적인 합성 봉을 만들고 canonical Python 계산 서비스를 호출하며
모든 write를 거절한다. `GET /metrics`에서 쓰기 시도·이력 조회·계산 횟수를 확인할 수
있다. CORS는 위 console origin만 허용한다. 이 검증 세션에 라이브 콘솔 로그인 상태를
불러오지 않는다.

2026-10-21에 대조한 공식 계약:
[Lightweight Charts 5.2 panes](https://tradingview.github.io/lightweight-charts/docs/panes),
[Bybit V5 Kline](https://bybit-exchange.github.io/docs/v5/market/kline),
[Binance 공식 connector Kline 파라미터](https://github.com/binance/binance-futures-connector-python/blob/main/binance/um_futures/market.py),
[KIS 공식 분봉 예제](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/inquire_time_itemchartprice/inquire_time_itemchartprice.py).
