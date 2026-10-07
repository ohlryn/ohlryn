# 2. 전략 백테스트하기

[시장 데이터 받기](market-data.md)에서 준비한 가격으로 전략을 실행하고,
거래 내역과 결과를 확인합니다.

## 전략과 설정 고르기

`examples/trading-workflow/bot.jsonc`를 엽니다. 제공된 `MomentumStrategy`는
종가가 이동평균보다 높으면 매수하고, 더 이상 높지 않으면 청산합니다.
예제는 20개 봉의 평균, 백테스트 초기 자금 10,000 USDT,
진입당 100 USDT를 사용합니다. 설정 방법을 보여 주는 값이므로
실제로 사용할 자금과 주문 크기는 직접 정하세요.

전략 코드는 `examples/live-walkthrough/workspace/strategies/momentum.py`에 있습니다.
자신의 전략을 쓰려면 같은 봇 파일의 workspace와 클래스를 바꿉니다.
필요할 때 [전략 작성](writing-a-strategy.md)과 [설정 상세](configuration.md)를 보세요.
결과를 해석하기 전에 수수료, 슬리피지, 펀딩 가정을 확인하세요.
시작 설정은 수수료를 반영하고 슬리피지와 펀딩은 꺼 둡니다.

## 실행하고 결과 읽기

```bash
ohlryn doctor --config examples/trading-workflow/bot.jsonc
ohlryn backtest --config examples/trading-workflow/bot.jsonc --output reports/runs --run-id first-backtest
ohlryn report reports/runs/first-backtest
```

`doctor`는 설정, 전략, 데이터 경로를 확인합니다. 백테스트 결과와 manifest는
`reports/runs/first-backtest`에 저장됩니다.
손익, 최대 낙폭, 거래 수, 비용과 개별 거래를 살펴보세요.
각 수치의 의미와 수치가 없는 이유는 [결과 읽기](reading-results.md)에서 설명합니다.

앙상블 중 일부 전략만 실행하려면 `--strategy` 뒤에 전략 ID를 지정합니다.

```bash
ohlryn backtest --config configs/ensemble.json --strategy redacted_cc879578b623a5ff sample-ladder
```

`--strategy`가 없으면 설정 파일의 모든 전략을 실행합니다. 선택한 전략은
설정 파일의 순서·자본 비중·위험 설정·스케줄을 그대로 사용하며, 단독 실행한다고
계좌 비중을 100%로 다시 맞추지 않습니다. 없는 ID를 지정하면 결과를 저장하기 전에
오류가 납니다.

터미널에서 실행하면 진행 막대와 경과 시간·예상 남은 시간이 표시됩니다.
기본 Python 엔진은 데이터 준비와 시뮬레이션 진행률을 전달합니다. 외부 백엔드는
실행·결과 저장 단계만 표시합니다. 출력을 파일이나 파이프로 보낼 때는
진행 막대를 표시하지 않습니다.

`ohlryn.toml` 프로젝트에 `[paths].root`가 있으면 `--output`을 생략해도
일반 봉 백테스트 결과가 `<root>/runs`에 저장됩니다. `--output`을 명시하면
그 경로가 우선합니다. 저장 루트가 없는 프로젝트의 기본값은 현재 실행 위치의
`./runs`입니다. 전략 코드와 시장 데이터의 별도 경로는
[프로젝트 경로 구조](project-layout.md#프로젝트-경로)를 참고하세요.

## Rust 포트로 더 빠르게 실행하기

전략은 같은 Python 클래스를 옮긴 Rust 포트로도 실행할 수 있습니다. 보통 몇 배
빠르고, 특히 파라미터 탐색과 walk-forward 분석에서 차이가 큽니다. 기준은 계속 Python
전략입니다. 포트는 같은 데이터에서 Python 전략과 같은 거래를 내야 합니다.
`ohlryn init`으로 만든 프로젝트에는 데모 전략의 Rust 포트가 `crates/strategies`에 이미
들어 있고, 프로젝트를 설치하면 `rust` 엔진으로 빌드됩니다.

```bash
uv sync
uv run ohlryn backtest --engine rust --config configs/crossover-spot.json --no-report
```

Rust toolchain이 필요합니다. Rust 전략을 고치거나 프로젝트의 Ohlryn 고정을 옮기면
`uv run`이 실행 전에 포트를 다시 빌드하고, 다시 빌드되지 않은 provider는 옛 코드나 옛
엔진으로 돌지 않고 실행을 거부합니다. 계좌 레버리지
한도처럼 포트가 지킬 수 없는 설정은 근사하지 않고 거부합니다. 전략을 옮기는 방법과
`rust` 엔진이 지원하는 범위는 [Rust provider](../rust-providers.md)에 있습니다.

검토한 결과는 보관하세요. 전략이나 설정을 바꿨다면 새 `--run-id`로 백테스트를
다시 실행합니다. 이전 결과를 덮어쓰지 마세요.
파라미터 탐색과 [추가 검증](research-to-live.md)은 전략을 더 살펴보고 싶을 때
선택해서 사용하는 도구입니다.

**다음:** 같은 전략을 [내 계좌에 연결하고 실행하기](account-and-trading.md)로 이어갑니다.

## 여러 설정과 로컬 브라우저 보고서

```bash
ohlryn backtest --config configs/breakout.json configs/pullback.json --engine python --report
ohlryn backtest --config configs/breakout.json --config configs/pullback.json --report
ohlryn report /absolute/path/to/runs/run-id --open --data /original/candle/root
ohlryn report /absolute/path/to/runs/run-id --open --no-browser
```

여러 완전한 candle 문서는 **공유 계좌 하나·artifact 하나**로 합쳐집니다.
전략의 파일/entry 순서, ID, weight, 파라미터, calendar를 보존하며 weight를
정규화하지 않습니다. `capital_weight: 1.0` 두 개는 그대로 `1.0`입니다.
파일별 비용·exchange 기본값 차이는 기존 전략별 override로 옮기고,
명시한 전략 override가 우선합니다. 계좌·기간·실행/mark/liquidation 정책과
해석한 workspace는 같아야 합니다. 중복 ID·잘못된 입력·충돌은 발행 전에
파일/field를 지목해 거부합니다. allocation은 기존처럼 설정 하나만 받습니다.

각 파일의 project workspace, 상대 schedule 경로와 인접 `.schedule.json`을
먼저 해석해 manifest receipt를 보존합니다. `--strategy`는 전체 병합 ID에
적용하며 순서/weight를 바꾸지 않습니다. `--data`·`--workspace`·`--output`은
기존 전역 경로 override입니다. project data/output root가 다르면 명시한
override가 필요합니다. JSON `data.dir` 대신 machine/project root를 사용합니다.

값 없는 `--report`는 **발행 후** token이 있는 `127.0.0.1` 세션을 열며 Ctrl-C로
종료합니다. 기본 `backtest-report` 전체 결과표(요약·통계 검증·연간·종목별·전략별·월간표)를
유지하며 `--renderer`·`--plain` 의미도 같습니다. `--no-report`는 터미널 결과표만 끕니다.
두 flag를 같이 쓰면 요약 없이 브라우저 보고서를 엽니다. headless Linux에서는
브라우저 실행을 건너뛰고 URL을 표시합니다. viewer/opener 실패에도 완료 artifact를
보존하고 절대경로의 재열기 명령을 안내합니다. allocation에서 `--report`를 쓰고
`--output`이 없으면 `./runs`에 발행합니다. 기존 backtest `--report DEFINITION`은
제거됐으며 개별 지표 JSON은 `ohlryn report <artifact> --definition <name>`입니다.

UI는 Ohlryn package에 포함되며 canonical equity·trades·orders·costs를 읽습니다.
자산/전략 선택, equity/drawdown, 월/연 및 기간별 성과, 거래 상세, 연결된 가격
차트와 JSON export를 제공합니다. 선택한 거래 PnL은 **순손익**입니다. 공유 계좌의
필터는 계좌 초기 자금에 선택 완료 거래의 순손익을 더한 **완료 거래 순손익 기여
곡선**을 보여줍니다. 각 거래 결과는 최종 청산 시점에 반영하며 partial exit와 비용은
그 최종 순손익에 포함됩니다. 원래 현금 발생 시점이나 장중 MTM을 복원한 곡선은 아닙니다.
ROI·CAGR·MDD는 이 기여 곡선 기준이며 별도로 수량을 계산한 독립 전략 백테스트가
아닙니다. 미청산 거래나 net PnL/청산 시점 누락이 있으면 이유와 함께 unavailable로
표시합니다. 모든 종목·전략을 선택하면 원래 계좌 리포트로 돌아갑니다.

Annual R은 canonical gross `annualized_r_multiple`과 연결하고, 필터 거래의 R도
원래 전체 계좌의 위험 점수를 유지합니다. 평균 거래 수익률은 gross PnL/원래 진입
계좌 자산이며, 거래 PnL %는 같은 자산을 분모로 한 net 값입니다. 연간 낙폭은 calendar
계좌 자산 기준이고 거래 수·승률은 최종 청산 연도의 net 결과 기준입니다. entry-year
기준 gross 연간 표를 섞지 않습니다. 선택 총비용은 gross−net이며, trade 귀속 기록이
없는 수수료·펀딩 분리는 unavailable과 이유를 유지합니다. 가격 차트는 주어진 data root 안의
run 입력만 읽고 warm-up/informative frame을 포함해 producer별 계약으로 fingerprint를
대조합니다. 새 native artifact는 내부 resample/보조 column 선언을 optional `price_inputs`로
기록합니다. 기존 native receipt도 trading-strategies redacted_22519de132dfa21e의 내부 marker를 포함해
원본 hash를 검증합니다.
재열기에 `--data`가 없거나 입력이 변경/누락되면 가격 차트 불가 이유를 표시합니다.
새 Python/native run은 실제 분석 프레임의 지표와 runtime `charts` 선언을 저장합니다.
스케줄 파라미터를 적용한 값이며 main/subplot의 line·scatter를 개별 토글할 수 있습니다.
결측은 차트의 빈 구간으로 남기고 저장된 지표를 재열 때 전략 workspace는 필요 없습니다.

지표를 저장하지 않은 과거 native run은
`ohlryn report <artifact> --open --data <root> --workspace <original-strategies>`로
복원을 선택할 수 있습니다. uv cache의 원본 provider archive, 동일한 전략 source,
Git SDK 이력과 Rust/maturin 빌드 도구가 필요합니다. 원본 구현·source와 전체 입력 지문을
검증한 뒤 임시 bridge에서 분석 column만 계산하며 거래를 다시 실행하지 않습니다.
source/입력이 다르거나 검증할 근거가 없으면 unavailable 이유를 표시합니다.
helper version을 기록하지 않은 과거 Python run도 복원하지 않습니다.
원본 artifact/data는 수정하지 않습니다. 저장되지 않은 거래별 비용 귀속·account mark는
계속 unavailable이고 빈 칸은 0이 아닙니다. Vector는 필요하지 않습니다.


차트는 최대 두 candle page를 유지합니다. 원본 입력 검증과 분석 지표 연결은 cache별
한 번 수행하고 이후 page는 timestamp index로 찾습니다. 연속 이동·로딩 중에도
chart/series/marker 객체와 UTC/KST formatter를 재사용합니다. 지표 토글로 비는
subplot pane의 선언 index를 유지하며, 이 최적화에서 가격·지표 값을 resample하지
않습니다.

자동 낙폭 차트는 최대 2,000점을 보내며 양 끝, 자산 극값, 가장 큰 낙폭 5개의 정확한
peak/trough/recovery와 원래 HWM을 보존합니다. 기본 marker는 큰 낙폭 3개만 표시하고,
**View**로 한 구간을 선택한 뒤 **Full range**로 전체 기간에 복귀합니다. Raw는 모든
관측치를 유지하고 timezone은 표시만 바꿉니다.

UI 소스는 Vector `36b552a8`에서 이관한 `apps/report`에 있습니다. package assets는
`npm ci --prefix apps/report`, `npm run build --prefix apps/report`로 다시 만듭니다.
