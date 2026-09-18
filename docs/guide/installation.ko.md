# 설치와 첫 실행

이 장에서는 예제를 실행한 뒤, 저장된 결과가 저장소의 예제 결과와 같은지 확인합니다.
Python 3.12 이상을 준비하고 [uv](https://docs.astral.sh/uv/getting-started/installation/)를
설치하세요. Ohlryn은 아직 패키지 인덱스에 없으므로 저장소에서 설치합니다.

마지막 명령은 설치 상태를 확인합니다. 끝에 `status: ok`가 있는지 보세요.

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

`doctor`는 실행에 필요한 패키지를 하나씩 불러옵니다. 빠진 것이 있으면
`status: error`와 함께 설치할 항목을 알려줍니다. `ok`는 필요한 패키지를 불러올 수
있다는 뜻입니다. 특정 설정 파일도 검사하려면 [막히는 지점 진단](troubleshooting.md)을 보세요.

Windows에서는 `.venv\Scripts\activate`로 환경을 활성화하세요.
uv 대신 pip를 쓰려면 가상 환경을 만들고 다음과 같이 설치합니다.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
ohlryn doctor
```

저장소를 복제하지 않고 기존 프로젝트에 설치하려면 SSH 주소를 사용하세요.
비공개 저장소에 접근할 권한이 필요합니다.

```bash
uv pip install git+ssh://git@github.com/ohlryn/ohlryn
```

## 커밋된 예제 그대로 돌리기

저장소 폴더에서 다음 명령을 실행하세요.

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc
```

거래 수가 5이고 결과 폴더가 표시되는지 확인하세요.
**아티팩트(artifact)**는 실행 결과를 저장한 파일 묶음입니다. 예제의 출력은 다음과 같습니다.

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

실행에 필요한 설정은 설정 파일에 들어 있습니다. 설정 파일 *안의* 경로는 그 파일이
있는 폴더를 기준으로 읽습니다. 다른 폴더에서 실행할 때는 `--config`에 설정 파일까지의
올바른 경로를 넘기면 됩니다.

먼저 핵심 수치를 보고, 비용과 월별 수익률을 확인하세요.
요약 아래에 지표 묶음을 추가하려면 `--report <name>`을 쓰세요. 여러 번 쓸 수 있습니다.
보고서를 숨기려면 `--no-report`를 씁니다. 요약 수치는 소수점 둘째 자리로 반올림됩니다.
`ohlryn report`로 저장된 값을 읽을 수 있습니다. 지표 묶음과 수치의 뜻은
[결과 읽기](reading-results.md)를 보세요.

`--renderer`는 보여주는 모양을 고릅니다. 계산된 값은 바뀌지 않습니다.

| `--renderer` | 표시 방식 |
|---|---|
| `summary-grid` (기본) | 핵심 지표를 두 열로 보여준 뒤 월별 수익률 표시 |
| `plain` | 모든 묶음의 모든 지표를 한 줄에 하나씩 표시. 값을 추가로 계산하거나 생략하지 않음 |

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc --renderer plain
```

주문 수량을 줄였거나 강제 청산했다는 진행 메시지는 진단 출력인 **stderr**로 갑니다.
결과는 stdout으로 갑니다. 그래서 `ohlryn backtest ... | grep artifact`를 써도
진단 메시지가 결과에 섞이지 않습니다.

## 같은 결과가 나오는지 확인하기

실행 ID와 생성 시각을 고정한 뒤 저장소의 예상 결과와 비교하세요.
성공하면 `IDENTICAL`이 표시됩니다.

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --run-id walkthrough --created-at 2026-07-01T00:00:00Z --output out

diff -r out/walkthrough examples/guide-walkthrough/expected && echo IDENTICAL
```

두 값을 고정하면 결과 파일이 **바이트 단위까지 같아야** 합니다.
생략하면 실행마다 새 `run_id`와 현재 시각이 붙고, 그 두 값만 달라집니다.
다른 부분도 다르다면 설정, 전략 소스, 캔들이 바뀌었는지 확인하세요.
[결과 읽기](reading-results.md)의 manifest에는 실행에 사용한 입력이 기록됩니다.

---
