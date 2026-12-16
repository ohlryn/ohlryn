---
title: "시장 데이터 받기"
section: "전략 연구"
purpose: "공개 시장 데이터를 받는 데는 계좌 키가 필요 없습니다."
---

# 1. 시장 데이터 받기

검증할 시장, 종목, 봉 주기, 기간을 고릅니다.

## 현재 받을 수 있는 데이터

`ohlryn download`로 다음 거래소의 **캔들 데이터(시가·고가·저가·종가·거래량)**를
받을 수 있습니다. 공개 데이터를 사용하므로 계좌 키는 필요하지 않습니다.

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

## 예제에 사용할 데이터

이 가이드는 **Binance USDⓈ-M의 BTC/USDT:USDT 시간봉**을 예제로 사용합니다.
`examples/trading-workflow/bot.jsonc` 하나를 백테스트부터 실거래까지 계속 씁니다.
명령은 저장소 루트에서 실행하세요.

설치가 필요하면 [설치 안내](installation.md)를 따르고, 네 장에서 사용할
추가 패키지를 설치합니다.

```bash
python -m pip install -e '.[live,server]'
```

## 가격 데이터 내려받기

```bash
ohlryn download --source binance --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --end 2024-04-01 --data ./data
```

공개 시장 데이터를 읽으므로 계좌 키는 필요하지 않습니다. 정상적으로 끝나면
`data/binance/futures/BTC_USDT_USDT-1h-futures.feather`에 캔들이 저장됩니다.
종료 코드 `0`이면 요청한 구간이 모두 있다는 뜻입니다.
누락이나 오류를 보고했다면 파일을 사용하기 전에 내용을 확인하세요.

시작 설정은 그 옆 `data/` 폴더를 읽고 `data.exchange`를 `binance`로 설정합니다.

Bybit 데이터를 쓰려면 다음 명령으로 받습니다.

```bash
ohlryn download --source bybit --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --end 2024-04-01 --data ./data
```

파일은 `data/bybit/futures/BTC_USDT_USDT-1h-futures.feather`에 저장됩니다.
같은 봇 파일의 `data.exchange`를 `bybit`으로 바꾸면 다음 장에서 이 데이터를 읽습니다.
실거래 거래소는 별도의 `venue.exchange` 설정으로 선택합니다.

다른 기간을 시험하려면 명령의 날짜를 바꾸세요.
시장이나 봉 주기를 바꿀 때는 다운로드와 봇 설정을 함께 바꿉니다.
파일 경로와 누락 처리는 [데이터 준비 상세](data.md)를 참고하세요.
펀딩·미결제약정 같은 추가 데이터의 거래소별 지원과 Python API는
[시장 데이터 수집 상세](../market-data-acquisition.md)에 정리되어 있습니다.

**다음:** 받은 가격으로 [전략 백테스트하기](backtesting.md)를 진행합니다.
