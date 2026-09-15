# 지표 레퍼런스

공개 표면을 소유하는 모듈에서 지표를 import합니다.

```python
import ohlryn.indicators as indicators

result = indicators.rsi(ohlcv, length=14)
```

패키지 루트는 이 함수들을 재수출하지 않습니다. 모든 함수는
`pandas.DataFrame`을 받아 인덱스를 보존하고, 입력을 변경하지 않은 채
`pandas.Series` 또는 `pandas.DataFrame`을 돌려줍니다. 이 모듈은 통일된 검증이나
오류 계층을 정의하지 않습니다 — 빠진 컬럼과 잘못된 파라미터는 그 아래 pandas나
NumPy의 동작을 그대로 유지합니다. 정확한 예외 타입은 공개 계약의 일부가
아닙니다. warm-up 행은 인과적으로 남습니다: 사용할 수 없는 값은 `NaN`(Supertrend의
nullable 추세 상태는 `pd.NA`)이며, **미래 행에서 거꾸로 채워진 값이 결코
아닙니다.**

## 네이밍 규칙

공개 표면은 네 가지 규칙을 따르며, 예외 없이 지켜집니다.

- **Callable**은 그 약어가 곧 이름인 경우 업계 표준 약어를 쓰고(`rsi`, `macd`,
  `adx`, `atr`), 그렇지 않으면 완전한 `snake_case`를 씁니다(`bollinger_bands`,
  `awesome_oscillator`). 이름은 단수이며, 아무것도 구분하지 못하는 한정어를
  달지 않습니다.
- **룩백 파라미터**는 언제나 `length`입니다. 여러 개를 받는 지표는 각각을 역할로
  한정하거나(`fast_length`, `signal_length`, `k_length`, `atr_length`), 참고
  문헌이 번호로 부르는 경우 위치로 한정합니다(`roc_length_1`, `length_2`).
  밴드 폭 파라미터는 언제나 `multiplier`이며 같은 방식으로 한정합니다
  (`upper_multiplier`, `multiplier_2`).
- **반환 컬럼**은 `snake_case`의 유효한 Python 식별자입니다. 그래서 모든 컬럼이
  `.itertuples()`, `.query()`, 속성 접근으로 닿습니다. 통로는 `upper`/`lower`,
  스토캐스틱 선은 `k`/`d`, 평활된 두 번째 선은 `signal`, 방향 쌍은
  `plus_di`/`minus_di`입니다.
- **반환된 Series는 자신의 callable 이름을 답니다.** `atr(frame).name`은
  `"atr"`이며 파생의 원본 컬럼이 아닙니다. 그래서 결과를 호출자의 프레임에
  이어 붙여도 `close`와 충돌하지 않습니다.

표는 기본 인자에 대한 0-기반 first-valid 위치를 열거합니다. 쉼표로 구분된 값은
문서화된 순서대로 반환 컬럼에 대응합니다. 지수 가중 지표는 위치 `0`에서
시작하는 것이 유효할 수 있습니다.

## 카테고리

지표는 무엇을 재는지와 어떤 스케일로 돌려주는지로 묶습니다. 결과를 어떻게 쓸지 —
가격에 겹쳐 그릴 수 있는지, 종목 간 비교가 되는지, 게이트로 쓸 수 있는지 — 를
가르는 것이 그 두 축이기 때문입니다.

| 카테고리 | 스케일 | 수 |
| --- | --- | --- |
| 추세 평활 | 가격 오버레이 | 21 |
| 밴드와 채널 | 가격 오버레이 | 5 |
| 가격 변환 | 가격 오버레이 | 5 |
| 변동성 | 가격 단위 / 퍼센트 | 10 |
| 방향 상태 | 이산 / 퍼센트 | 6 |
| 레짐과 추세 강도 | 무차원, 무방향 | 12 |
| 모멘텀과 오실레이터 | 자체 스케일 | 30 |
| 거래량과 자금 흐름 | 자체 스케일 | 13 |

## 추세 평활

가격 스케일 오버레이입니다. 전부 *평활한 가격이 어디인가*에 답하고, 윈도우에 가중을 주는 방식만 다릅니다.

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `sma(dataframe, length=10)` | `close` | Series | 9 |
| `ema(dataframe, length=10)` | `close` | Series | 0 |
| `wma(dataframe, length=10)` | `close` | Series | 9 |
| `hma(dataframe, length=10)` | `close` | Series; Alan Hull's three-stage WMA | 11 |
| `t3(dataframe, length=10, vfactor=0.7)` | `close` | Series | 54 |
| `vwma(dataframe, length=10)` | `close`, `volume` | Series | 9 |
| `smma(dataframe, length=10)` | `close` | Series | 0 |
| `tema(dataframe, length=10)` | `close` | Series | 0 |
| `dema(dataframe, length=10)` | `close` | Series | 0 |
| `zlema(dataframe, length=10)` | `close` | Series | 4 |
| `kama(dataframe, length=10, fast_length=2, slow_length=30)` | `close` | Series | 10 |
| `alma(dataframe, length=10, offset=0.85, sigma=6)` | `close` | Series | 9 |
| `trima(dataframe, length=10)` | `close` | Series | 9 |
| `swma(dataframe, length=10)` | `close` | Series | 9 |
| `sinma(dataframe, length=10)` | `close` | Series | 9 |
| `rma(dataframe, length=10)` | `close` | Series | 0 |
| `pwma(dataframe, length=10)` | `close` | Series | 9 |
| `linreg(dataframe, length=10)` | `close` | Series | 9 |
| `fwma(dataframe, length=10)` | `close` | Series | 9 |
| `tsf(dataframe, length=14)` | `close` | Series | 13 |
| `vwap(dataframe)` | `high`, `low`, `close`, `volume` | Series; running, not session-anchored | 0 |

## 밴드와 채널

선이 아니라 통로를 돌려주는 가격 스케일 오버레이입니다. 모든 밴드 컬럼은 `upper*`/`lower*`입니다.

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `bollinger_bands(dataframe, length=20, multiplier=2)` | `close` | DataFrame: `upper`, `middle`, `lower` | 19, 19, 19 |
| `keltner(dataframe, length=20, atr_length=10, multiplier=2.0)` | `high`, `low`, `close` | DataFrame: `upper`, `middle`, `lower`; width from average true range | 10, 0, 10 |
| `donchian(dataframe, length=20)` | `high`, `low` | DataFrame: `upper`, `middle`, `lower`; the window's own extremes | 19, 19, 19 |
| `fibonacci_bollinger_bands(dataframe, length=200, multiplier=3.0)` | `high`, `low`, `close`, `volume` | DataFrame: `upper_236`, `upper_382`, `upper_500`, `upper_618`, `upper_764`, `upper_1000`, `lower_236`, `lower_382`, `lower_500`, `lower_618`, `lower_764`, `lower_1000`, `hlc3`, `basis`, `deviation` | 199, 199, 199, 199, 199, 199, 199, 199, 199, 199, 199, 199, 0, 199, 199 |
| `linreg_channel(dataframe, length=30, multiplier_1=0.5, multiplier_2=1.0, multiplier_3=1.5)` | `close` | DataFrame: `upper_1`, `lower_1`, `upper_2`, `lower_2`, `upper_3`, `lower_3` | 29, 29, 29, 29, 29, 29 |

## 가격 변환

한 봉을 대표 가격 하나로 줄이거나 평활한 캔들로 다시 씁니다. 윈도우가 없으니 warm-up도 없습니다.

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `hl2(dataframe)` | `high`, `low` | Series | 0 |
| `hlc3(dataframe)` | `high`, `low`, `close` | Series | 0 |
| `hlcc4(dataframe)` | `high`, `low`, `close` | Series | 0 |
| `ohlc4(dataframe)` | `open`, `high`, `low`, `close` | Series | 0 |
| `heikin_ashi(dataframe)` | `open`, `high`, `low`, `close` | DataFrame: `ha_open`, `ha_high`, `ha_low`, `ha_close`; candles smoothed against their own previous body | 0, 0, 0, 0 |

## 변동성

방향 없는 움직임의 크기입니다. `atr`는 가격 단위이고, `natr`는 같은 개념을 가격 대비 퍼센트로 돌려줍니다.

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `atr(dataframe, length=14)` | `high`, `low`, `close` | Series; Wilder smoothing | 14 |
| `natr(dataframe, length=14)` | `high`, `low`, `close` | Series; `atr` as a percentage of close | 14 |
| `adr(dataframe, length=14)` | `high`, `low` | Series | 13 |
| `cvi(dataframe, length=10, roc_length=10)` | `high`, `low` | Series | 10 |
| `mass_index(dataframe, fast_length=9, slow_length=25)` | `high`, `low` | Series | 24 |
| `rvi(dataframe, length=14, stdev_length=10)` | `close` | Series; relative volatility index, not `rvgi` | 22 |
| `stdev(dataframe, length=5, multiplier=1.0)` | `close` | Series | 4 |
| `variance(dataframe, length=5, multiplier=1.0)` | `close` | Series | 4 |
| `avgdev(dataframe, length=14)` | `close` | Series | 13 |
| `bandwidth(dataframe, length=20, multiplier=2.0)` | `close` | Series; band span against the basis | 19 |

## 방향 상태

시장이 어느 쪽에 서 있는지입니다. 상태를 들고 다닙니다 — `supertrend`는 뒤집히고, `adx`/`dmi`는 두 방향을 서로 견줍니다.

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `adx(dataframe, length=14)` | `high`, `low`, `close` | DataFrame: `adx`, `plus_di`, `minus_di`; Wilder smoothing | 27, 14, 14 |
| `adxr(dataframe, length=14)` | `high`, `low`, `close` | Series | 40 |
| `dmi(dataframe, length=14)` | `high`, `low`, `close` | DataFrame: `plus_di`, `minus_di`; Wilder smoothing; the pair `adx` reports | 14, 14 |
| `supertrend(dataframe, length=10, multiplier=3.0)` | `high`, `low`, `close` | DataFrame: `upper`, `lower`, `in_uptrend`, `supertrend` | 10, 10, 10, 10 |
| `aroon(dataframe, length=14)` | `high`, `low` | DataFrame: `aroon_down`, `aroon_up` | 14, 14 |
| `vortex(dataframe, length=14)` | `high`, `low`, `close` | DataFrame: `plus_vi`, `minus_vi` | 14, 14 |

## 레짐과 추세 강도

무차원이고 방향이 없습니다. 어느 쪽인지가 아니라 얼마나 *추세적인지*를 말합니다. 신호 자체보다는 방향 규칙에 거는 게이트로 씁니다.

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `chop(dataframe, length=14, atr_length=1, ln=False, scalar=100)` | `high`, `low`, `close` | Series | 14 |
| `vhf(dataframe, length=28)` | `high`, `low`, `close` | Series | 28 |
| `cti(dataframe, length=12)` | `close` | Series; NumPy Pearson correlation against time | 11 |
| `ker(dataframe, length=14)` | `close` | Series | 14 |
| `squeeze(dataframe, length=20, bollinger_multiplier=2.0, keltner_multiplier=1.5, atr_length=10)` | `high`, `low`, `close` | DataFrame: `momentum`, `squeezed`, `released`; `squeezed` and `released` are nullable and never both true | 38, 19, 19 |
| `correlation(dataframe, length=30)` | `high`, `low` | Series | 29 |
| `beta(dataframe, length=5)` | `high`, `low` | Series; the low's sensitivity to the high | 5 |
| `percent_rank(dataframe, length=100)` | `close` | Series | 100 |
| `percentile(dataframe, length=30, percent=50.0)` | `close` | Series; nearest-rank | 29 |
| `linreg_slope(dataframe, length=14)` | `close` | Series | 13 |
| `linreg_angle(dataframe, length=14, to_degrees=True)` | `close` | Series | 13 |
| `linreg_intercept(dataframe, length=14)` | `close` | Series | 13 |

## 모멘텀과 오실레이터

속도, 레인지 안에서의 위치, 두 평활 사이의 간격을 자체 스케일로 읽습니다.

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `macd(dataframe, fast_length=12, slow_length=26, signal_length=9)` | `close` | DataFrame: `macd`, `signal`, `histogram` | 0, 0, 0 |
| `rsi(dataframe, length=14)` | `close` | Series | 14 |
| `stochastic(dataframe, k_length=14, d_length=3, smooth_k=1, stoch_type='fast')` | `high`, `low`, `close` | DataFrame: `fast_k`, `fast_d`; fast, slow, full, or all `k`/`d` variants | 13, 15 |
| `stochastic_k(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `stochastic_kd(dataframe, k_length=14, d_length=3, smooth_k=1)` | `high`, `low`, `close` | DataFrame: `k`, `d` | 13, 15 |
| `stochastic_rsi(dataframe, length=14, k_length=5, d_length=3)` | `close` | DataFrame: `k`, `d` | 18, 20 |
| `kdj(dataframe, length=9, signal_length=3)` | `high`, `low`, `close` | DataFrame: `k`, `d`, `j` | 8, 8, 8 |
| `awesome_oscillator(dataframe, fast_length=5, slow_length=34)` | `high`, `low` | Series | 33 |
| `bear_power(dataframe, length=13)` | `low`, `close` | Series | 0 |
| `bull_power(dataframe, length=13)` | `high`, `close` | Series; the other half of Elder's pair | 0 |
| `ultimate_oscillator(dataframe, length_1=7, length_2=14, length_3=28, weight_1=4, weight_2=2, weight_3=1)` | `high`, `low`, `close` | Series | 28 |
| `momentum(dataframe, length=10)` | `close` | Series | 10 |
| `roc(dataframe, length=10, scalar=100)` | `close` | Series | 10 |
| `slope(dataframe, length=1, as_angle=False, to_degrees=False)` | `close` | Series; price slope or optional angle | 1 |
| `williams_percent_range(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `percent_b(dataframe, length=20, multiplier=2.0)` | `close` | Series; 0 and 1 are the bands; price may sit outside | 19 |
| `zscore(dataframe, length=20)` | `close` | Series; deviations from the mean; `pgo`'s sibling | 19 |
| `kst(dataframe, roc_length_1=10, roc_length_2=15, roc_length_3=20, roc_length_4=30, sma_length_1=10, sma_length_2=10, sma_length_3=10, sma_length_4=15, signal_length=9)` | `close` | DataFrame: `kst`, `signal` | 44, 52 |
| `pgo(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `ppo(dataframe, fast_length=12, slow_length=26, signal_length=9, scalar=100, mamode='ema')` | `close` | DataFrame: `ppo`, `signal`, `histogram`; `mamode` is `ema` or `sma` | 0, 0, 0 |
| `psl(dataframe, length=12, scalar=100, drift=1)` | `close` | Series | 12 |
| `qqe(dataframe, length=14, smooth_length=5, factor=4.236, mamode='ema', drift=1)` | `close` | DataFrame: `qqe`, `rsi`, `rsi_ma`, `upper`, `lower`, `trend` | 15, 14, 14, 15, 15, 15 |
| `rsx(dataframe, length=14)` | `close` | Series | 26 |
| `rvgi(dataframe, length=14, swma_length=4)` | `open`, `high`, `low`, `close` | DataFrame: `rvgi`, `signal` | 16, 19 |
| `cci(dataframe, length=14)` | `high`, `low`, `close` | Series | 13 |
| `cmo(dataframe, length=14)` | `close` | Series | 14 |
| `trix(dataframe, length=30)` | `close` | Series | 1 |
| `tsi(dataframe, long_length=25, short_length=13)` | `close` | Series | 1 |
| `dpo(dataframe, length=20)` | `close` | Series | 19 |
| `bop(dataframe)` | `open`, `high`, `low`, `close` | Series | 0 |

## 거래량과 자금 흐름

거래량을 입력으로 삼거나 거래량으로 가중한 가격을 쓰는 지표입니다.

| Callable과 파라미터 | 필요한 컬럼 | 반환 | 기본 first valid |
| --- | --- | --- | --- |
| `efi(dataframe, length=13, mamode='ema', drift=1)` | `close`, `volume` | Series; `mamode="sma"` selects rolling smoothing, otherwise EMA | 1 |
| `mpi(dataframe, volume_length=14, price_length=14)` | `close`, `volume` | Series; smoothed volume-weighted price pressure | 26 |
| `pvo(dataframe, fast_length=12, slow_length=26, signal_length=9, scalar=100)` | `volume` | DataFrame: `pvo`, `signal`, `histogram` | 0, 0, 0 |
| `svapo(dataframe, length=8, cutoff=1, upper_multiplier=1.5, lower_multiplier=1.3, stdev_length=100)` | `open`, `high`, `low`, `close`, `volume` | DataFrame: `svapo`, `upper`, `lower` | 45, 144, 144 |
| `obv(dataframe)` | `close`, `volume` | Series | 0 |
| `ad(dataframe)` | `high`, `low`, `close`, `volume` | Series | 0 |
| `chaikin_oscillator(dataframe, fast_length=3, slow_length=10)` | `high`, `low`, `close`, `volume` | Series | 0 |
| `cmf(dataframe, length=20)` | `high`, `low`, `close`, `volume` | Series | 19 |
| `mfi(dataframe, length=14)` | `high`, `low`, `close`, `volume` | Series | 14 |
| `pvt(dataframe)` | `close`, `volume` | Series | 0 |
| `nvi(dataframe)` | `close`, `volume` | Series | 0 |
| `pvi(dataframe)` | `close`, `volume` | Series | 0 |
| `rvol(dataframe, length=20)` | `volume` | Series | 20 |

`adx`는 TA-Lib/Wilder의 인과적 lookback을 따릅니다. DI 값은 `length`에서
시작하고 ADX는 `2 * length - 1`에서 시작합니다. `dmi`는 그 같은 쌍을 돌려주므로
모듈의 방향 답은 둘이 아니라 하나입니다. `supertrend`는 ATR이 준비됐을 때만
시작하며 호출자의 프레임에 `atr` 컬럼을 덧붙이지 않습니다.

`atr`는 Wilder로 평활한 true range이고 `natr`는 `100 * atr / close`이므로 둘은
구성상 일치합니다. true range는 직전 종가가 필요해서 첫 봉에는 없고, 그래서 이를
쓰는 지표는 봉 수만으로 짐작하는 것보다 한 봉 늦게 시작합니다.

`mpi`는 `volume_length`를 상대 거래량에, `price_length`를 압력 평활 단계에
적용합니다. 그래서 두 공개 파라미터가 모두 실효를 갖습니다.

판독 둘은 퇴화 입력에 나머지와 다르게 답합니다. `wma`는 종가가 처음 비는 지점에서
멈추고 계속 멈춰 있습니다. 다른 가중평균은 전부 그 구멍이 윈도우를 벗어나면
재개합니다. `hma`는 자신을 이루는 두 `wma` 단계를 통해 그 성질을 물려받습니다.
`natr`는 종가가 0인 곳에서 0이 아니라 미정의입니다. 가격에 대고 재는 판독은
가격이 없는 곳에서는 값을 갖지 않기 때문입니다.

`stochastic`은 세 모드를 %K 평활량으로 가릅니다 — `fast`는 평활하지 않고, `slow`는
3봉, `full`은 `smooth_k`를 씁니다. `rsi`와 `kdj`는 움직임이 없는 봉에서 `0`이 아니라
`NaN`을 보고합니다. 움직임이 없다는 것은 극단적인 판독이 아니라 판독의 부재입니다.

## 동작 기준선

기본 호출 계약은 결정적인 600행 OHLCV fixture에 대해 고정돼 있습니다. 모든 공개
callable에 대해 반환 종류, 컬럼, dtype, first-valid 위치, 반올림된 수치 digest를
기록합니다. 이관 출처는 vector-backtester 커밋
`d3bdbdd024a0c0b7cfd4be95082815f93d76f0d6`입니다.

callable 30개는 여전히 그 출처를 정확히 재현합니다. 25개는 더 이상 재현하지
않습니다. 이름이 주장하는 정의로 옮겼기 때문입니다 — 참고 문헌이 Wilder라고 하는
곳에는 Wilder 평활을, 차트 플랫폼이 쓰는 곳에는 모표준편차를, 보고 대상 봉을
버리지 않는 가중을 씁니다. fixture의 `scope`가 두 집합을 모두 열거합니다.

| 교정됨 | 무엇이 바뀌었나 |
| --- | --- |
| `atr`, `natr` | Wilder로 평활한 true range. `natr`는 이제 `100 * atr / close`입니다. |
| `rsi` | rolling 평균이 아니라 Wilder 평활. 무변동 구간은 미정의입니다. |
| `dmi` | Wilder 평활이며 `adx`가 보고하는 것과 같은 쌍입니다. |
| `bollinger_bands` | 모표준편차. 기준선을 `middle`로 돌려줍니다. |
| `fibonacci_bollinger_bands` | 모표준편차. |
| `swma`, `sinma`, `pwma` | 윈도우의 모든 봉에 가중을 주는 가중치. `swma(frame, 3)`은 정확히 `close.shift(1)`이었습니다. |
| `trima` | 짝수 윈도우에 대해 TA-Lib이 정의하는 2단계 평균. |
| `hma` | 평활 단계에 `round(sqrt(length))`. |
| `kdj` | `1 / signal_length`로 평활. 레인지가 죽은 구간은 미정의입니다. |
| `kst` | 변화율이 이미 퍼센트라 바깥의 100배를 제거했습니다. |
| `rvgi` | 이 지표가 정의된 대칭 `(1, 2, 2, 1)` 가중. |
| `vhf` | 고가·저가가 아니라 최고·최저 종가. 기본 length 28. |
| `stochastic` | `fast`, `slow`, `full`이 이제 %K 평활량으로 갈립니다. |
| `ppo` | 정의대로 지수이동평균을 기본값으로 씁니다. |
| `psl` | 프레임에 `open`이 있든 없든 상승 마감 봉의 비율. |
| `rsx` | 워밍업 동안 값을 내지 않습니다. 리터럴 `50.0`이 사라졌습니다. |
| `svapo` | 하락 레그가 하락하는 거래량 추세를 읽습니다. |
| `qqe` | 래칫이 걸리는 밴드와, 두 교차 방향을 가르는 추세. |
| `supertrend` | Wilder의 ATR 위에 세웁니다. |
| `chop`, `pgo`, `ultimate_oscillator` | 인라인 사본 3벌 대신 공유 true range 하나. |

모든 교정은 `tests/test_indicator_references.py`에 독립적으로 기술돼 있습니다. 이
모듈이 아니라 참고 문헌에서 각 정의를 다시 쓰고, 정의가 강제하는 성질을
확인합니다 — 가중평균이 직선에서 가져야 하는 지연, 유계 판독이 차지할 수 있는
범위, 가격 스케일 판독이 단위 변경에서 보여야 하는 동변성입니다.

`cti`는 NumPy 구현으로 Pearson-r 동작을 보존하며 SciPy를 런타임 의존성으로
들이지 않습니다.

## TA-Lib과의 일치

callable 102개 중 69개는 널리 쓰이는 라이브러리에 대응물이 있고, **전부 CI에서
검사합니다.**

`tests/fixtures/talib-reference.json`이 600행 프레임에 대한 TA-Lib 0.6.4의 답을
담고 있어서 TA-Lib 설치 없이 대조가 돌아갑니다. TA-Lib을 빌드하려면 테스트
환경에 없는 C 라이브러리가 필요하고, 답을 기록해 두는 것이 그 제약을 넘기는
방법입니다. 판독 네 개는 TA-Lib에 대응물이 없어 `ta` 0.11에서 가져왔고 fixture가
어느 것인지 밝힙니다. 입력 프레임은 저장하지 않고 시드에서 재생성하며, 대조가
읽는 행만 남깁니다.

나머지 33개는 두 라이브러리 어디에도 없습니다. 그쪽의 근거는
`tests/test_indicator_references.py`의 나머지입니다. 다른 구현이 아니라 참고
문헌에서 각 정의를 다시 쓰고, 정의가 강제하는 성질을 확인합니다 — 가중평균이
직선에서 가져야 하는 지연, 유계 판독이 차지할 수 있는 범위, 가격 스케일 판독이
단위 변경에서 보여야 하는 동변성입니다.

- **지수이동평균의 시드가 다르고, Ohlryn은 pandas를 따릅니다.**
  `ewm(adjust=False)`는 첫 관측에서 출발하므로 `ema`, `dema`, `tema`, `macd`,
  `ppo`, `pvo`가 `0`행부터 값을 보고합니다. TA-Lib은 첫 `length`행의 단순평균으로
  시드하고 그 전에는 아무것도 보고하지 않습니다. 둘 다 관례이고 — `ta`와
  pandas-ta가 pandas 쪽을 씁니다 — 시드가 씻겨 나가면서 수렴하므로 대조는
  안정된 행을 읽습니다. `t3`만 예외로, 내부에서 평균으로 시드한 지수 평균을
  쓰기 때문에 첫 행부터 TA-Lib과 일치합니다.
- **warm-up은 호출 단위가 아니라 컬럼 단위로 보고합니다.** `stochastic`은
  `fast_k`를 13행에 내놓지만 TA-Lib은 두 출력이 함께 시작하도록 15행까지
  채웁니다. `kst`와 `efi`는 가능한 첫 행부터 채우는 `ta`보다 늦게 시작합니다.
  양쪽이 모두 값을 내는 구간에서는 값이 일치합니다.

`beta`, `percentile`, `rvol`은 모호한 정의에 대해 더 뻔한 쪽이 아니라 TA-Lib의
해석을 따릅니다. `beta`는 고가에 대한 저가를 적합하고, `percentile`은 두 값
사이를 보간하는 대신 윈도우가 실제로 가졌던 값을 보고하며, `rvol`은 봉을 그
이전 봉들에 견주어 급등이 자기 기준선을 희석하지 못하게 합니다. 셋 다 기록된
fixture가 고정합니다.

## 오더플로

여기 있는 모든 callable은 캔들을 읽고, 캔들은 **누가 스프레드를 건넜는지**를
기록하지 않습니다. 그것을 흉내 내는 판독이 몇 개 있지만 측정하는 것은 없습니다.

`ad`와 `cmf`는 종가가 봉 안 어디에 마감했는지로 거래량을 나누고, `obv`는 변화의
부호로 봉 전체를 한쪽에 몰아주며, `mfi`, `bop`, `efi`, `pvt`는 가격과 거래량의
다른 조합에서 같은 것을 추정합니다. 합리적인 추정이지만 여전히 추정입니다 —
호가를 때려서 산 100계약과 지정가로 받은 100계약이 같은 고가·저가·총량을 남기므로,
정반대의 오더플로가 같은 봉 모양을 낼 수 있습니다.

엔진이 실제로 들고 있는 것은 체결보다 거칠고 캔들보다 곱습니다. `taker_volume`
시장 시계열이 구간별 `taker_buy_volume`과 `taker_buy_quote_volume`을 — 이미
집계된 공격자 측 거래량을 — 담고 있어서, 봉의 부호 있는 불균형은 아무것도 추정하지
않고 `2 * taker_buy_volume - volume`으로 나옵니다. 전략은
[시장 데이터 계약](market-data.md)이 설명하는 시장 시계열 reader로 이것을 읽으며,
그 시계열 자신의 timeframe에 묶입니다. 오늘 기준 한계가 둘 있습니다 — Binance
소스만 이것을 제공하고, 이 모듈의 어떤 callable도 이것을 소비하지 않습니다. 전부
캔들 프레임을 받기 때문입니다.

입력 세 가지가 통째로 없고, 각각이 판독 한 계열을 봉쇄합니다.

- **공격자 방향이 붙은 체결 기록.** 없으면 누적 거래량 델타가 봉 단위로만
  존재하고, 봉 안에서 벌어지는 다이버전스는 보이지 않습니다.
- **봉 안의 가격별 거래량.** footprint 차트, point of control, value area의
  상단과 하단은 전부 봉 레인지에 걸친 분포인데, 거래량 숫자 하나는 그것을 이미
  뭉개 버린 값입니다.
- **호가 깊이 스냅샷.** 불균형, 흡수, order flow imbalance는 양쪽에 걸린 잔량을
  읽는데, 캔들도 집계 시계열도 그것을 담지 않습니다.

이것을 닫는 일은 지표 작업이기 전에 데이터 수집이고, 순서도 그렇습니다 — 두 번째
취득 경로, 캔들보다 두세 자릿수 큰 시계열을 위한 저장 구조, 그리고 전략이 그것을
어떻게 받을지에 대한 결정입니다. 캔들 프레임에 미리 집계해 붙일지, 자기 인과성
경계를 가진 별도 프레임으로 줄지. 그 뒤에야 지표가 읽을 것이 생깁니다. 이 모듈의
결함이 아니라 후속 작업입니다.

## 이름 변경

네이밍 규칙을 적용하면서 callable 여섯 개의 이름이 바뀌었습니다. 이것은 하드
리네임입니다 — 옛 이름은 별칭으로 남지 않고 사라집니다. 이름이 바뀐 callable은
전부 이전과 같은 값을 돌려줍니다. 바뀐 것은 이름과 파라미터, 컬럼 라벨뿐입니다.
대응표는 동작 fixture의 `scope.renames`에 기록돼 있습니다.

| 제거됨 | 대체 | 이유 |
| --- | --- | --- |
| `directional_indicators` | `dmi` | 복수형이고, 형제인 `adx`는 약어인데 혼자 풀어 썼습니다. |
| `simple_stochastic_oscillator` | `stochastic_k` | `simple_`은 아무것도 구분하지 못했습니다. %K 선을 돌려줍니다. |
| `traditional_stochastic_oscillator` | `stochastic_kd` | `traditional_`은 아무것도 구분하지 못했습니다. %K와 %D를 돌려줍니다. |
| `toss_std_ev_all` | `linreg_channel` | 불투명하고 `_all`은 의미가 없었습니다. 실체는 선형회귀 채널입니다. |
| `mom` | `momentum` | `slope`와 `stochastic`은 풀어 쓰는데 흔한 단어 하나만 잘려 있었습니다. |
| `know_sure_thing` | `kst` | 자기 출력 컬럼을 이미 `kst`로 라벨하고 있었습니다. |

파라미터와 컬럼 이름 변경은 표면 전체에 적용되며 위 표에서 확인할 수 있습니다.
기존 코드에 나타날 가능성이 높은 것들은 다음과 같습니다.

| 제거됨 | 대체 |
| --- | --- |
| `window`, `period`, `window_size` | `length` |
| `fast_period`, `slow_period`, `signal_period` | `fast_length`, `slow_length`, `signal_length` |
| `k_period`, `d_period` | `k_length`, `d_length` |
| `std_dev`, `mult`, `dev_h`, `dev_l`, `std1`-`std3` | `multiplier`, `upper_multiplier`, `lower_multiplier`, `multiplier_1`-`multiplier_3` |
| `+di`, `-di` | `plus_di`, `minus_di` |
| `fast_%K`, `%K`, `%D` | `fast_k`, `k`, `d` |
| `upper_band`, `up_band`, `dn_band`, `upperband`, `svapo_upper` | `upper` |
| `upper_0.236`, `upper_1` | `upper_236`, `upper_1000` |
| `kst_signal` | `signal` |
