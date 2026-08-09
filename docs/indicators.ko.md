# 지표 레퍼런스

공개 표면을 소유하는 모듈에서 지표를 import합니다.

```python
import ohlryn.indicators as indicators

result = indicators.rsi(ohlcv, window_size=14)
```

패키지 루트는 이 함수들을 재수출하지 않습니다. 모든 함수는
`pandas.DataFrame`을 받아 인덱스를 보존하고, 입력을 변경하지 않은 채
`pandas.Series` 또는 `pandas.DataFrame`을 돌려줍니다. 이 모듈은 통일된 검증이나
오류 계층을 정의하지 않습니다 — 빠진 컬럼과 잘못된 파라미터는 그 아래 pandas나
NumPy의 동작을 그대로 유지합니다. 정확한 예외 타입은 공개 계약의 일부가
아닙니다. warm-up 행은 인과적으로 남습니다: 사용할 수 없는 값은 `NaN`(Supertrend의
nullable 추세 상태는 `pd.NA`)이며, **미래 행에서 거꾸로 채워진 값이 결코
아닙니다.**

표는 기본 인자에 대한 0-기반 first-valid 위치를 열거합니다. 쉼표로 구분된 값은
문서화된 순서대로 반환 컬럼에 대응합니다. 지수 가중 지표는 위치 `0`에서
시작하는 것이 유효할 수 있습니다.

## 이동평균과 변동성

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `atr(dataframe, window=14)` | `high`, `low`, `close` | Series | 13 |
| `sma(dataframe, window=10)` | `close` | Series | 9 |
| `ema(dataframe, window=10)` | `close` | Series | 0 |
| `wma(dataframe, window=10)` | `close` | Series | 9 |
| `hma(dataframe, window=10)` | `close` | Series. Alan Hull의 3단계 WMA | 11 |
| `t3(dataframe, period=10, vfactor=0.7)` | `close` | Series | 54 |
| `vwma(dataframe, window=10)` | `close`, `volume` | Series | 9 |
| `smma(dataframe, window=10)` | `close` | Series | 0 |
| `tema(dataframe, window=10)` | `close` | Series | 0 |
| `dema(dataframe, window=10)` | `close` | Series | 0 |
| `zlema(dataframe, window=10)` | `close` | Series | 4 |
| `kama(dataframe, period=10, fast_sc=2, slow_sc=30)` | `close` | Series | 10 |
| `natr(dataframe, period=14)` | `high`, `low`, `close` | Series | 14 |
| `alma(dataframe, window=10, offset=0.85, sigma=6)` | `close` | Series | 9 |
| `trima(dataframe, window=10)` | `close` | Series | 10 |
| `swma(dataframe, window=10)` | `close` | Series | 9 |
| `sinma(dataframe, window=10)` | `close` | Series | 9 |
| `rma(dataframe, window=10)` | `close` | Series | 0 |
| `pwma(dataframe, window=10)` | `close` | Series | 9 |
| `linreg(dataframe, window=10)` | `close` | Series | 9 |
| `fwma(dataframe, window=10)` | `close` | Series | 9 |
| `bollinger_bands(dataframe, window=20, std_dev=2)` | `close` | DataFrame: `upper_band`, `lower_band` | 19, 19 |
| `fibonacci_bollinger_bands(dataframe, length=200, mult=3.0)` | `high`, `low`, `close`, `volume` | DataFrame: upper 6종, lower 6종, `hlc3`, `basis`, `dev` | bands 199, `hlc3` 0 |

## 추세와 방향

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `chop(dataframe, period=14, atr_period=1, ln=False, scalar=100)` | `high`, `low`, `close` | Series | 13 |
| `directional_indicators(dataframe, period=14)` | `high`, `low`, `close` | DataFrame: `plus_di`, `minus_di` | 13, 13 |
| `supertrend(dataframe, window=10, multiplier=3.0)` | `high`, `low`, `close` | DataFrame: `up_band`, `dn_band`, nullable `in_uptrend`, `supertrend` | 9, 9, 9, 9 |
| `toss_std_ev_all(dataframe, window=30, std1=0.5, std2=1.0, std3=1.5)` | `close` | DataFrame: `lower1`, `upper1`, `lower2`, `upper2`, `lower3`, `upper3` | 29 for all |
| `vhf(dataframe, period=120)` | `high`, `low`, `close` | Series | 120 |
| `cti(dataframe, length=12)` | `close` | Series. 시간에 대한 NumPy Pearson 상관 | 11 |
| `adx(dataframe, period=14)` | `high`, `low`, `close` | DataFrame: `adx`, `+di`, `-di`. Wilder 평활 | 27, 14, 14 |
| `ker(dataframe, period=14)` | `close` | Series | 14 |

`adx`는 TA-Lib/Wilder의 인과적 lookback을 따릅니다 — DI 값은 `period`에서,
ADX는 `2 * period - 1`에서 시작합니다. `period` 행 이전이거나 그 지점에서는 세
컬럼이 모두 NaN이고, 그 이후에는 ADX가 더 긴 warm-up을 이어가는 동안 DI가
사용 가능할 수 있습니다. 모든 prefix가 정렬된 프레임을 돌려줍니다.
`supertrend`는 ATR이 사용 가능할 때만 시작하며, 호출자의 프레임에 `atr` 컬럼을
결코 추가하지 않습니다.

## 모멘텀과 오실레이터

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `macd(dataframe, fast_period=12, slow_period=26, signal_period=9)` | `close` | DataFrame: `macd`, `signal`, `histogram` | 0, 0, 0 |
| `rsi(dataframe, window_size=14)` | `close` | Series | 13 |
| `stochastic(dataframe, k_period=14, d_period=3, smooth_k=1, stoch_type="fast")` | `high`, `low`, `close` | DataFrame. fast·slow·full 또는 전체 `%K`/`%D` 변형 | fast: 13, 15 |
| `awesome_oscillator(dataframe, fast_period=5, slow_period=34)` | `high`, `low` | Series | 33 |
| `bear_power(dataframe, period=13)` | `low`, `close` | Series | 0 |
| `ultimate_oscillator(dataframe, period1=7, period2=14, period3=28, weight1=4, weight2=2, weight3=1)` | `high`, `low`, `close` | Series | 27 |
| `mom(dataframe, period=10)` | `close` | Series | 10 |
| `mpi(dataframe, volume_period=14, price_period=14)` | `close`, `volume` | Series. 평활된 거래량 가중 가격 압력 | 26 |
| `williams_percent_range(dataframe, window=14)` | `high`, `low`, `close` | Series | 13 |
| `simple_stochastic_oscillator(dataframe, window=14)` | `high`, `low`, `close` | Series | 13 |
| `traditional_stochastic_oscillator(dataframe, k_period=14, d_period=3, smooth_k=1)` | `high`, `low`, `close` | DataFrame: `%K`, `%D` | 13, 15 |
| `kdj(dataframe, length=9, signal=3)` | `high`, `low`, `close` | DataFrame: `k`, `d`, `j` | 8, 8, 8 |
| `know_sure_thing(dataframe, roc1=10, roc2=15, roc3=20, roc4=30, sma1=10, sma2=10, sma3=10, sma4=15, signal=9)` | `close` | DataFrame: `kst`, `kst_signal` | 44, 52 |
| `pgo(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `ppo(dataframe, fast_period=12, slow_period=26, signal_period=9, scalar=100, mamode="sma")` | `close` | DataFrame: `ppo`, `signal`, `histogram`. `mamode`는 `sma` 또는 `ema` | 25, 25, 25 |
| `psl(dataframe, length=12, scalar=100, drift=1)` | `close`. `open`이 있으면 시가→종가 방향을 씁니다 | Series | 11 |
| `qqe(dataframe, length=14, smooth=5, factor=4.236, mamode="ema", drift=1)` | `close` | DataFrame: `qqe`, `rsi`, `rsi_ma`, `upperband`, `lowerband`, `trend` | 14, 13, 13, 14, 14, 0 |
| `roc(dataframe, length=10, scalar=100)` | `close` | Series | 10 |
| `rsx(dataframe, length=14)` | `close` | Series | 13 |
| `rvgi(dataframe, length=14, swma_length=4)` | `open`, `high`, `low`, `close` | DataFrame: `rvgi`, `signal` | 16, 19 |
| `slope(dataframe, length=1, as_angle=False, to_degrees=False)` | `close` | Series. 가격 기울기 또는 선택적 각도 | 1 |

`mpi`는 `volume_period`를 상대 거래량에, `price_period`를 압력 평활 단계에
적용합니다. 그래야 두 공개 파라미터가 모두 실제로 작동합니다.

## 거래량

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `efi(dataframe, window=13, mamode="ema", drift=1)` | `close`, `volume` | Series. `mamode="sma"`면 rolling 평활, 아니면 EMA | 1 |
| `svapo(dataframe, window=8, cutoff=1, dev_h=1.5, dev_l=1.3, stdevper=100)` | `open`, `high`, `low`, `close`, `volume` | DataFrame: `svapo`, `svapo_upper`, `svapo_lower` | 47, 146, 146 |
| `pvo(dataframe, fast_period=12, slow_period=26, signal_period=9, scalar=100)` | `volume` | DataFrame: `pvo`, `signal`, `histogram` | 0, 0, 0 |

## 동작 기준선

기본 호출 계약은 결정적인 600행 OHLCV fixture에 대해 고정돼 있습니다. 모든 공개
callable에 대해 반환 종류, 컬럼, dtype, first-valid 위치, 반올림된 수치 digest를
기록합니다. 참조 이관 기준선은 vector-backtester 커밋
`d3bdbdd024a0c0b7cfd4be95082815f93d76f0d6`입니다.

그 기준선 대비 승인된 동작 교정은 다음과 같습니다.

- `hma`: Alan Hull의 3단계 가중이동평균 공식을 복원합니다.
- `mpi`: `price_period`가 최종 압력 평활을 제어하게 합니다.
- `supertrend`: 입력 변경과 미래 의존 warm-up 역채움을 제거합니다.
- `adx`: Wilder/TA-Lib의 warm-up과 평활 의미를 씁니다.

`cti`는 NumPy 구현으로 Pearson-r 동작을 보존하며 SciPy를 런타임 의존성으로
들이지 않습니다.
