---
title: "시장 데이터 받기"
section: "전략 연구"
purpose: "공개 시장 데이터를 받는 데는 계좌 키가 필요 없습니다."
---

# 1. 시장 데이터 받기

검증할 시장, 종목, 봉 주기, 기간을 고릅니다.

## 현재 받을 수 있는 데이터

`ohlryn download`는 계좌 키 없이 공개 **캔들 데이터(시가·고가·저가·종가·거래량)**를 받습니다.

| 거래소 | 지원 시장 | `--source` |
| --- | --- | --- |
| Binance | 현물, USDⓈ-M 선물(USDT·USDC 정산) | `binance` |
| Bybit | 현물, 선형 선물(USDT·USDC 정산) | `bybit` |
| OKX | 현물, 무기한 스왑(USDT·USDC 정산) | `okx` |
| Hyperliquid | USDC 정산 무기한 선물 | `hyperliquid` |

받을 수 있는 종목·봉 주기·과거 기간은 거래소와 시장마다 다릅니다.
현물은 `BTC/USDT`, USDT 정산 선물은 `BTC/USDT:USDT`처럼 적습니다.
Hyperliquid는 `BTC/USDC:USDC`처럼 적습니다.
코인으로 정산하는 역선물은 현재 수집 범위에 포함되지 않습니다.

이 표는 데이터 수집 범위입니다. **내장 실거래 커넥터는 Binance USDⓈ-M과
Bybit V5 선물, KIS 미국 주식을 지원**합니다. 암호화폐 현물·OKX·Hyperliquid 실거래용 내장 커넥터는 없습니다.

## 새 프로젝트에서 시세 받기

[올린 설치](installation.md)에서 만든 `my-project`에서 실행하세요.
`configs/my-strategy.jsonc`에는 바이낸스 USDⓈ-M, BTC/USDT:USDT, 1시간 봉이
설정되어 있습니다. 다운로드는 이 설정을 읽어 백테스트에 필요한 펀딩 비율도 받습니다.

```bash
ohlryn download --config configs/my-strategy.jsonc --start 2024-01-01 --end 2024-04-01 --data ./data
```

봉은 `data/binance/futures/BTC_USDT_USDT-1h-futures.feather`에 저장됩니다.
종료 코드가 `0`이면 요청한 자료를 사용할 수 있습니다. 오류나 누락이 있으면
백테스트 전에 확인하세요.

다음 명령도 같은 `./data` 폴더를 읽습니다. 다운로드는 기존 파일에 자료를
합칩니다. 다른 기간만 따로 시험하려면 새 폴더를 만들고 두 명령에 같은
`--data` 경로를 지정하세요.

**다음** · [백테스트 실행하고 결과 읽기](backtesting.md).
