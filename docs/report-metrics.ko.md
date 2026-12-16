---
title: "지표 계산법"
section: "분석과 검증"
purpose: "같은 이름의 지표도 계산 방법이 다를 수 있습니다. 올린의 정의를 확인하세요."
---

# 리포트 지표 레퍼런스

이 문서는 Ohlryn이 실제로 계산하고 렌더링하는 지표를 설명합니다. 일반적인 금융
용어집이 아닙니다. Ohlryn이 특정한 계산 방식을 택한 곳은 그 선택을 명시합니다.
버전이 붙은 산술과 availability 규칙의 normative 기준은
[run artifact reporting 계약](run-artifact-reporting.md)에 있습니다.

아래 예시는 커밋된 `examples/guide-walkthrough`를
`created_at=2026-07-01T00:00:00Z`로 실행한 결과입니다.

```text
Time Range: 2026-01-01T00:00:00.000000Z ~ 2026-06-29T00:00:00.000000Z
  ROI                 13.84% │   MDD                 -1.07%
  CAGR                30.27% │   Trade MDD           -0.32%
  Win Rate             80.0% │   Calmar               95.27
  Market In Time      77.65% │   Underwater             21d
                             │   Trades                   5
  Commission: -23.3 │ Funding: -121.1 │ Slippage: -7.2 │ P&L Impact: -151.7

Monthly Returns
----------------------------------------------------------------------------------------------------------------------------
      | Total  |   01   |   02   |   03   |   04   |   05   |   06   |   07   |   08   |   09   |   10   |   11   |   12   |
----------------------------------------------------------------------------------------------------------------------------
2026  | 13.84% |  0.0%  | 1.22%  | 1.87%  | 4.53%  | 1.77%  | 3.77%  |        |        |        |        |        |        |
----------------------------------------------------------------------------------------------------------------------------
```

## 요약 격자 읽기

기본 `summary-grid` renderer는 `generic-summary`, `trade-quality`,
`growth-profile`, `drawdown-profile`에서 격자를 만듭니다. 터미널에서는 값을
반올림하지만 `ohlryn report`는 canonical 지표 정밀도를 유지합니다.

| 라벨 | Canonical 출처 | 재는 것 |
|---|---|---|
| Time Range | `period_start`, `period_end` | 첫 번째와 마지막 종가 MTM equity 관측의 시각입니다. |
| ROI | `roi` | 끝점 수익률 `(마지막 MTM equity / 첫 MTM equity - 1) × 100`입니다. 양 끝 equity에 열린 포지션의 mark가 있으면 그것도 포함합니다. |
| CAGR | `cagr` | 같은 끝점 성장을 관측한 fractional calendar-day 기간에 365.25일/년으로 연환산합니다. 연도별 수익률의 평균이 아닙니다. |
| Win Rate | `trade-quality.win_rate` | `net_pnl`이 있는 거래 중 `net_pnl`이 엄격히 양수인 거래의 비율입니다. P&L이 0인 거래는 승리가 아닙니다. |
| Market In Time | `market_in_time` | 관측한 equity 기간 중 하나 이상의 거래가 열려 있던 시간의 비율입니다. 거래 구간은 관측 기간으로 자르고, 겹친 시간은 한 번만 셉니다. |
| MDD | `mtm_mdd` | 종가 MTM equity가 그때까지의 종가 MTM 고점에서 가장 깊게 내려간 signed 낙폭입니다. 0 또는 음수입니다. |
| Trade MDD | `realized_mdd` | FX 환산을 선언한 런은 기준 통화 `equity` 곡선의 signed 최대 낙폭입니다. 기존 단일 통화 런은 열린 mark를 제거한 `realized_equity`를 사용합니다. 개별 거래의 최대 손실을 뜻하지 않습니다. |
| Calmar | renderer에서 유도 | 반올림하지 않은 canonical 입력으로 `CAGR / abs(realized_mdd)`를 계산한 뒤 소수 둘째 자리로 반올림합니다. Ohlryn은 의도적으로 **화면의 MDD가 아니라 realized MDD**를 씁니다. realized MDD가 0이거나 unavailable이면 표시하지 않습니다. |
| Underwater | `max_underwater_days` | 종가 MTM equity 고점에서 그 고점을 회복할 때까지 가장 길게 걸린 시간입니다. 런이 고점 아래에서 끝나면 회복하지 못한 꼬리도 셉니다. |
| Trades | `generic-summary.trade_count` | 런의 거래 레코드 수입니다. 다른 definition이 모든 레코드를 채점할 수 있는지와 무관합니다. |

Win Rate를 제외하면 요약은 scalar 0 셀을 그리지 않습니다. `present`인 0과 요약에서
생략된 셀을 구분해야 하면 `--renderer plain`이나 `ohlryn report`를 쓰세요.

## 세 가지 drawdown mark

서로 다른 equity 경로를 쓰므로 이 지표들이 다르게 나오는 것은 정상입니다.

| 지표 | Mark하는 경로 | Running peak | 나타나는 곳 |
|---|---|---|---|
| `mtm_mdd` | 각 종가 mark의 계좌인 `equity` | 종가 mark `equity` | 요약의 `MDD` |
| `intrabar_mdd` | 각 관측 안에서 공급된 최악 mark인 `min_equity` | 종가 mark `equity` | `drawdown-profile`; 연도 단위 counterpart는 연도별 표의 `L.MDD(%)` |
| `realized_mdd` | FX 런은 기준 통화 `equity`; 그 외에는 열린 mark를 제거한 `realized_equity` | 고점과 같은 기준 | 요약의 `Trade MDD`; 연도 단위 counterpart는 `T.MDD(%)` |

`intrabar_mdd`는 관측 안에서 계좌가 얼마나 깊게 mark됐는지 답합니다. stop이나 margin
검사가 볼 수 있는 종류의 수준입니다. `realized_mdd`는 banked capital이 얼마나
떨어졌는지 답합니다. 둘 다 종가 기반 `mtm_mdd`를 대체하지 않습니다.

## 비용 부호와 P&L Impact

비용 레코드는 ledger 규약을 씁니다. 양수 amount는 charge이고, 음수 commission이나
funding amount는 rebate 또는 credit입니다. 요약은 0이 아닌 각 성분의 부호를 뒤집어
표시합니다. 따라서 commission charge `23.3`은 `Commission: -23.3`으로 보이고,
음수 funding cost는 양수 Funding impact로 보입니다.

`P&L Impact`는 raw commission, funding, slippage ledger amount 합의 부호를 뒤집은
값이며, 반올림 전 화면 impact들의 합입니다. 각 성분과 합계를 독립적으로 반올림하므로
눈에 보이는 소수 첫째 자리 값들을 더하면 `P&L Impact`와 반올림 한 단위만큼 다를 수
있습니다. 보고용 합계이며 반드시 `gross_pnl - net_pnl`이나 cost ledger의 cash delta와
같지는 않습니다. Slippage의 경제적 영향은 불리해진 체결가에 이미 반영됩니다. 비용
레코드는 그 영향을 보고할 뿐이므로 현금에서 두 번 차감하면 안 됩니다.

기저 회계 구분은 [회계 기준—gross와 net](guide/advanced.md#회계-기준--gross와-net)을
따르세요.

## 월별 값과 Total

각 mark-to-mark 변화는 뒤쪽 equity 관측이 속한 달에 넣고 그 달 안에서 복리로
합성합니다. 관측이 없는 달은 지표 series에서 flat `0%`이고, 전체 관측 범위 밖의 달은
격자에서 빈칸입니다.

`Total`은 같은 해의 `yearly_returns` 값입니다. 터미널에서 반올림하기 전 canonical
월별 값을 더하지 않고 복리로 합성합니다.

```text
Total = ((1 + Jan/100) × ... × (1 + Dec/100) - 1) × 100
```

그래서 walkthrough의 canonical 월별 값 6개를 복리로 합성하면 `13.84%`입니다.
산술 합계는 연간 수익률이 아닙니다. 화면의 각 달과 `Total`은 독립적으로 반올림하므로
소수 둘째 자리 셀만 복리 계산하면 조금 다를 수 있습니다(walkthrough 화면 셀은 `13.83%`).

## 등록된 definition 12종

중요한 경우 definition ID가 회계 기준을 말합니다. `trade-quality`는 `net_pnl`을,
모든 `gross-` definition은 `gross_pnl`을 씁니다. 아래 표는 독자를 위한 지도이고,
완전한 산술과 decline reason은 reporting 계약이 소유합니다.

| Definition | 답하는 질문 | 주요 지표 |
|---|---|---|
| `annual-drawdown-profile` | 각 calendar year에 종가 mark, intrabar, realized 경로가 얼마나 깊게 하락했는가? | `annual_mtm_drawdown`, `annual_intrabar_drawdown`, `annual_realized_drawdown` |
| `cost-breakdown` | 보고된 비용은 어떤 cost-ledger 성분으로 이루어졌는가? | `commission_cost_total`, `funding_cost_total`, `slippage_cost_total` |
| `drawdown-profile` | 종가 MDD 외에 전체 런의 intrabar와 banked-capital 낙폭은 얼마나 나빴는가? | `intrabar_mdd`, `realized_mdd` |
| `generic-summary` | 언제 돌았고, 양 끝 MTM equity가 무엇을 벌었고 얼마나 떨어졌으며, 레코드는 몇 건 생겼는가? | `period_start`, `period_end`, `roi`, `mtm_mdd`, `trade_count`, `cost_total`, `liquidation_count` |
| `gross-annual-attribution` | Gross로 채점할 수 있는 거래를 어느 해에 어느 side로 열었고 얼마나 이겼는가? | `annual_stats`: 전체·long·short 거래 수와 승률 |
| `gross-attribution` | 어떤 instrument와 strategy가 gross 거래 결과를 만들었는가? | `instrument_stats`, `strategy_stats`: 거래 수, 승률, gross P&L, profit factor, long/short 분해 |
| `gross-r-multiple` | 각 거래가 선언하거나 재구성한 risk 1단위당 어떤 edge를 냈고, 연간으로는 무엇을 뜻하는가? | 거래별 R, 평균, sample 표준편차, 평균/편차, 거래 빈도, 연환산 R |
| `gross-running-capital-quality` | 먼저 열린 거래들의 최종 gross 결과를 누적해 재구성한 capital에 비해 gross 거래 성과는 어땠는가? | 승률·평균 수익률, reward-to-risk, profit factor, 최장 non-winning streak |
| `gross-trade-quality` | 진입 시 관측한 MTM equity에 비해 gross 거래 성과는 어땠는가? | `entry_scored_trade_count`, `win_rate`, `avg_trade_return` |
| `growth-profile` | 종가 mark equity가 관측 기간과 calendar period에 걸쳐 어떻게 복리 성장했는가? | `cagr`, `max_underwater_days`, `monthly_returns`, `yearly_returns` |
| `statistical-validation` | Gross running-capital 거래 수익률을 bootstrap resample했을 때 연환산 성장은 얼마나 안정적인가? | `cagr_ci`: 95% 하한·상한과 point estimate |
| `trade-quality` | 비용 후 거래가 무엇을 달성했고 관측 기간을 얼마나 점유했는가? | 거래 수, net 승률·P&L 합계, profit factor, `trade_cost_total`, long/short 수, `market_in_time` |

## 출력 표면

CLI가 제공하는 `--renderer` 선택지는 3개입니다.

- `backtest-report`는 캔들 백테스트의 기본입니다. 전략을 판정할 때 보는 리포트를 이 순서로
  그립니다: 요약과 비용 줄, 통계 검증(`render_statistical_validation`), 연간표
  (`render_yearly_report_table`), 그룹이 둘 이상이면 `gross-attribution`의 종목별·전략별 성적 표
  (종목이 30개를 넘으면 개수만 표시), 월간 수익률 격자. `summary-grid`와 일부러 다릅니다: 요약에
  `R Multiple`(`gross-r-multiple.annualized_r_multiple`)이 있고, Win Rate는 gross 기준
  (`gross-trade-quality.win_rate` — 비용 차감 전 결과의 부호로 승패)이며, Commission은 비용 원장의
  수수료+슬리피지이고, 모든 값은 소수 둘째 자리로 저장한 수치라 Calmar도 반올림된 CAGR·Trade MDD로
  계산합니다. 색상은 터미널에서만 쓰고 `--plain`으로 끕니다.
- `summary-grid`는 할당 백테스트의 기본입니다. 압축 요약, 비용 줄, year-by-month 격자를 그린 뒤
  값 없는 `--report`로 로컬 브라우저 보고서를 엽니다. 개별 definition은
  `ohlryn report <artifact> --definition <name>`으로 조회합니다.
- `plain`은 요청한 각 definition의 모든 지표를 출력하고 unavailable state와 reason을
  보존합니다. Plain layout에 필요한 unit은 표시하지만, 값만으로 분명한 scalar unit과
  structured-value unit은 의도적으로 생략합니다. 요청한 definition이 없으면 요약이 쓰는
  definition 4종을 출력합니다.

공개 Python helper 2개가 legacy-compatible 전문 화면을 추가로 그리지만
`--renderer` 선택지는 아닙니다.

- `render_statistical_validation`은 `H₀=50%`에 대한 양측 binomial Win Rate 검정을
  그립니다. 진입 시점 equity 대비 gross 거래 수익률을 화면의 소수 둘째 자리로 반올림한
  뒤 양수인 거래가 승리이고 분모는 전체 거래 레코드 수입니다. Bootstrap `CAGR 95% CI`,
  그리고 model에 benchmark가 있으면 benchmark 수익률과
  `Alpha = ROI - benchmark return`도 그립니다. 이 CAGR 구간은
  gross running-capital 거래 수익률을 resample하므로 point estimate가 끝점 equity 기반
  `growth-profile.cagr`와 같을 필요는 없습니다.
- `render_yearly_report_table`은 `yearly_returns`에서 `Annual(%)`을,
  세 가지 연도별 drawdown 경로에서 `MDD(%)`·`L.MDD(%)`·`T.MDD(%)`를,
  거래를 연 해에 귀속한 gross 거래 수·승률을 그립니다. `Long(%)`과 `Short(%)`은
  다릅니다. 각 기여분은 `price difference × order quantity × side / entry-time equity`이며,
  price difference는 reduce/close order의 requested price와 거래의 entry execution
  price 사이에서 구합니다. 이를 해당 order의 calendar year에 합산합니다.

지표 availability는 세 상태이고 정의되지 않는 비율은 0이 아닙니다. 터미널을 읽는 대신
JSON을 소비한다면 [reporting 계약의 metric values와 definition 절](run-artifact-reporting.md#metric-값)을
확인하세요.
