# 설치와 첫 실행

Python 3.12 이상이 필요합니다.

먼저 [uv](https://docs.astral.sh/uv/getting-started/installation/)를 설치하세요. Ohlryn은 아직
패키지 인덱스에 배포되지 않았으므로 체크아웃에서 설치합니다.

```bash
git clone git@github.com:ohlryn/ohlryn.git
cd ohlryn
uv sync
source .venv/bin/activate

ohlryn doctor
```

```
Ohlryn 0.0.1a0
Python 3.12.6
  pandas 3.0.5
  numpy 2.5.2
  pandas_market_calendars 5.4.0
  pyarrow 21.0.0
status: ok
```

`doctor`는 패키지를 import하는 데 그치지 않고 **런이 실제로 여는 것**을 하나씩
열어봅니다. 하나라도 없으면 `status: error`와 함께 무엇을 설치해야 하는지
알려줍니다. 여기서 `ok`가 나왔다면 다음 명령이 임포트에서 죽지는 않습니다.

config를 넘기면 **그 런이 시작될 수 있는지까지** 답합니다 — [막히는 지점 진단](troubleshooting.md)을 보세요.

Windows에서는 `.venv\Scripts\activate`로 환경을 활성화하세요. uv를 설치하고 싶지 않다면
표준 라이브러리의 가상 환경과 pip를 사용하면 됩니다.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
ohlryn doctor
```

레포를 clone하지 않고 기존 프로젝트 환경에 Ohlryn을 설치하려면 SSH URL을 사용하세요
(레포는 private입니다).

```bash
uv pip install git+ssh://git@github.com/ohlryn/ohlryn
```

## 커밋된 예제 그대로 돌리기

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc
```

```
run_id: walkthrough
trades: 5
artifact: runs/walkthrough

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

이게 전부입니다. config 하나가 런 전체를 진술하므로 명령줄에 다시 적을 것이
없습니다. 예제는 **어느 디렉터리에서 실행해도** 동작합니다 — config가 선언한
경로는 config 파일 자신의 위치를 기준으로 풀리기 때문입니다.

런이 끝나면 결과를 함께 답합니다. 핵심 수치, 그것을 거래하는 데 든 비용,
그리고 연×월 수익률 격자입니다. 요약은 여기까지입니다 — 등록된 지표 묶음은
저마다 수십 개의 수치를 담고 있어서, 전부 찍으면 정작 중요한 몇 개가 묻힙니다.
요약 아래에 묶음을 더 붙이려면 `--report <이름>`(반복 가능), 아무것도
출력하지 않으려면 `--no-report`입니다. 이 수치들은 터미널 한 칸에 맞추려고
소수점 둘째 자리로 반올림한 것이고, 아티팩트가 가진 값은 `ohlryn report`가
답합니다. 등록된 묶음 전체와 각 수치의 의미는
[결과 읽기](reading-results.md)에 있습니다.

**어떻게** 그리는지는 **무엇을** 그리는지와 별개의 선택입니다. `--renderer`가
레이아웃을 고르며, 이것을 바꾼다고 측정된 수치가 달라지지는 않습니다 —
그중 무엇을 어떤 모양으로 보는지만 달라집니다.

| `--renderer` | 그리는 것 |
| --- | --- |
| `summary-grid` (기본) | 위의 요약 — 핵심 지표 2단 배치 후 연×월 격자 |
| `plain` | 모든 묶음의 모든 지표를 한 줄에 하나씩, 유도도 생략도 없이 |

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc --renderer plain
```

런이 진행 중에 하는 이야기(자본 부족으로 주문을 줄였다, 강제 청산이 일어났다
등)는 **stderr**로 갑니다. 그래서 `ohlryn backtest ... | grep artifact` 같은
파이프가 안전합니다.

## 같은 결과가 나오는지 확인하기

`run_id`와 시각을 명시하면 커밋된 골든과 **바이트 단위로 같은** 산출물이
나옵니다.

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --run-id walkthrough --created-at 2026-07-01T00:00:00Z --output out

diff -r out/walkthrough examples/guide-walkthrough/expected && echo IDENTICAL
```

두 값을 생략하면 매 실행 새 `run_id`와 현재 시각이 붙습니다. 그 둘만 달라지고
나머지는 동일합니다. 재현이 안 된다면 config·전략 소스·캔들 중 무언가가 달라진
것이고, [결과 읽기](reading-results.md)의 manifest가 어느 쪽인지 알려줍니다.

---
