---
title: "올린 설치와 새 프로젝트 만들기"
section: "처음 시작하기"
open_sections: 3
---

# 올린 설치와 새 프로젝트 만들기 {#설치와-첫-실행}

Git과 [uv](https://docs.astral.sh/uv/getting-started/installation/)를 먼저
설치하세요. 이 안내에서는 최신 올린 소스를 Python 3.13에 설치하고, 모의 거래에
필요한 `live` 추가 패키지도 함께 받습니다. 새 프로젝트를 만들 폴더에서 실행하세요.

```bash
uv tool install --python 3.13 'ohlryn[live] @ git+https://github.com/ohlryn/ohlryn.git'
uv tool update-shell
```

같은 폴더에서 새 터미널을 열면 `ohlryn` 명령을 사용할 수 있습니다.

```bash
ohlryn doctor
ohlryn init my-project
cd my-project
```

`doctor`의 출력에서 `status: ok`를 확인하세요. 새 프로젝트에는
`configs/my-strategy.jsonc`와 `strategies/my_strategy.py`가 있습니다.

**다음** · `my-project`에서 [시장 시세 받기](market-data.md)로 이어갑니다.
모의 거래까지 공개 시세를 사용하며 계좌와 API 키는 필요하지 않습니다.

## 저장소의 합성 예제로 연습하기 {#synthetic-walkthrough}

아래 예제는 저장소에 들어 있는 데이터로 거래 5건을 재현합니다.
PyPI의 올린 0.1.0a1과 Python 3.12 또는 3.13으로도 실행할 수 있습니다.

## 1. 설치 확인 {#소스에서-설치하기}

=== "macOS / Linux"

    ```bash
    python3 -m venv .venv
    source .venv/bin/activate
    python -m pip install ohlryn==0.1.0a1
    ohlryn doctor
    ```

=== "Windows PowerShell"

    ```powershell
    python -m venv .venv
    .\.venv\Scripts\Activate.ps1
    python -m pip install ohlryn==0.1.0a1
    ohlryn doctor
    ```

Python 3.14 이상에서는 pip가 지원하지 않는 Python 버전이라고 표시합니다. uv가 있다면 첫 명령 대신 `uv venv --python 3.13 --seed .venv`로 새 환경을 만드세요.

uv로 독립 CLI를 설치하려면 `uv tool install --python 3.13 ohlryn==0.1.0a1`을 실행하세요. uv가 패키지의 Python 상한을 적용하지 않으므로 명령에서 3.13을 지정합니다.

색인에서 설치 가능한 판이 이 알파뿐이면 `python -m pip install ohlryn`만으로도 설치할 수 있습니다. 정확히 0.1.0a1을 설치하려면 위처럼 버전을 고정하세요. pip가 사전 릴리스도 후보에 넣어 버전을 고르게 하려면 `python -m pip install --pre ohlryn`을 사용하세요.

**설치 확인** · `status: ok`

[설치 문제](troubleshooting.md) · [봇 배포하기](deploying.md)

## 2. 예제 실행 {#커밋된-예제-그대로-돌리기}

이 예제에 필요한 `examples/` 파일은 저장소에 있습니다. Git으로 소스를 받은 뒤 가상 환경을 켠 채 실행하세요. PyPI에서 설치한 CLI를 그대로 씁니다.

```bash
git clone https://github.com/ohlryn/ohlryn.git
cd ohlryn
ohlryn backtest --config examples/guide-walkthrough/config.jsonc --data examples/guide-walkthrough/data --run-id walkthrough --output runs
```

**결과 확인** · `trades: 5` · 저장 위치 `runs/walkthrough`

<details class="opt" markdown="1">
<summary>같은 예제를 다시 실행하려면?</summary>

다시 실행할 때는 `--run-id walkthrough`의 이름을 바꾸고 결과를 열 때도 같은 이름을 쓰세요.

</details>

## 3. 결과 열기

```bash
ohlryn report runs/walkthrough --definition generic-summary
```

[첫 거래의 손익과 비용 확인하기 →](reading-results.md)
{ .guide-next }

<details class="opt" markdown="1">
<summary>전체 출력과 진단 메시지</summary>

```
run_id: walkthrough
trades: 5
artifact: runs/walkthrough

Time Range: 2026-01-01 00:00:00+00:00 ~ 2026-06-29 00:00:00+00:00
  ROI                 13.84% │   MDD                 -1.07%
  CAGR                30.27% │   Trade MDD           -0.32%
  R Multiple         795.45R │   Calmar               28.33
  Win Rate             80.0% │   Underwater             21d
  Market In Time      77.65% │   Trades                   5
  Commission: -23.3 │ Slippage: -7.2 │ Funding: -121.1 │ P&L Impact: -151.7

Statistical checks
  Win Rate test: 80.0% vs H₀=50%  p=0.3750  [not significant] — too few trades or a weak edge
  CAGR 95% CI:   [12.2% ~ 55.2%]  point estimate: 32.0% — above zero, but only 5 trades

Yearly returns
+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+
| Year  |Annual(%) |Long(%) |Short(%) |MDD(%) |L.MDD(%) |T.MDD(%) |Trades |Win(%) |L.Trades |L.Win(%) |S.Trades |S.Win(%) |
+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+
| 2026  |     13.8%|   14.0%|     0.0%|  -1.1%|    -1.2%|    -0.3%|      5|  80.0%|        5|    80.0%|        0|     0.0%|
+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+

By pair, after costs
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+
|       Pair        | Trades  | Win(%)  |   PnL   |   PF    |Long PnL |Short PnL |L.Trades |S.Trades |
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+
|DEMO/USDT          |        3|    66.7%| +1,419.9|   120.26| +1,419.9|      +0.0|        3|        0|
|DEMOPERP/USDT:USDT |        2|   100.0%| +1,347.5|  no loss| +1,347.5|      +0.0|        2|        0|
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+
|Total              |        5|    80.0%| +2,767.5|   233.44| +2,767.5|      +0.0|        5|        0|
+-------------------+---------+---------+---------+---------+---------+----------+---------+---------+

By strategy, after costs
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+
|   Strategy    |  Trades   |  Win(%)   |    PnL    |    PF     | Long PnL  | Short PnL | L.Trades  | S.Trades  |
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+
|crossover-perp |          2|     100.0%|   +1,347.5|    no loss|   +1,347.5|       +0.0|          2|          0|
|crossover-spot |          3|      66.7%|   +1,419.9|     120.26|   +1,419.9|       +0.0|          3|          0|
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+
|Total          |          5|      80.0%|   +2,767.5|     233.44|   +2,767.5|       +0.0|          5|          0|
+---------------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+-----------+

Monthly returns
-----------------------------------------------------------------------------------------------------------------------------
      | Total  |  Jan   |  Feb   |  Mar   |  Apr   |  May   |  Jun   |  Jul   |  Aug   |  Sep   |  Oct   |  Nov   |  Dec   |
-----------------------------------------------------------------------------------------------------------------------------
2026  | 13.84% |  0.0%  | 1.22%  | 1.87%  | 4.53%  | 1.77%  | 3.77%  |        |        |        |        |        |        |
-----------------------------------------------------------------------------------------------------------------------------
Open report: ohlryn report runs/walkthrough --open --data examples/guide-walkthrough/data
```

다른 폴더에서 실행하면 `--config`에 설정 파일 경로를 지정하세요. 파일 안의 상대 경로는 설정 파일 위치가 기준입니다.

먼저 핵심 수치를 보고, 비용과 월별 수익률을 확인하세요.
출력된 `Open report` 명령으로 저장된 실행을 브라우저에서 열 수 있습니다.
값 없는 `--report`로 로컬 브라우저 보고서를 엽니다. 개별 지표는
`ohlryn report <artifact> --definition <name>`으로 조회합니다. 기존 backtest
`--report <name>` 문법은 제거됐습니다.

보고서를 숨기려면 `--no-report`를 씁니다. 요약 수치는 소수점 둘째 자리로 반올림됩니다.
`ohlryn report`로 저장된 값을 읽을 수 있습니다. 지표 묶음과 수치의 뜻은
[결과 읽기](reading-results.md)를 보세요.

`--renderer`는 보여주는 모양을 고릅니다. 계산된 값은 바뀌지 않습니다. 색상은 터미널에서만 쓰고, `--plain`으로 끌 수 있습니다.

| `--renderer` | 표시 방식 |
|---|---|
| `backtest-report` (캔들 백테스트 기본) | 전체 리포트: 핵심 지표와 비용 줄, 통계 검증, 연간표, 종목·전략이 둘 이상이면 종목별·전략별 성적 표, 월간 수익률 |
| `summary-grid` (할당 백테스트 기본) | 핵심 지표를 두 열로 보여준 뒤 월별 수익률 표시 |
| `plain` | 모든 묶음의 모든 지표를 한 줄에 하나씩 표시. 값을 추가로 계산하거나 생략하지 않음 |

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data --renderer plain
```

결과는 stdout으로, 수량 조정·강제 청산 알림은 **stderr**로 보냅니다. `ohlryn backtest ... | grep artifact`는 결과만 검색합니다.

</details>

## 같은 결과가 나오는지 확인하기

실행 ID와 생성 시각을 고정한 뒤 저장소의 예상 데이터와 비교하세요.
성공하면 `IDENTICAL`이 표시됩니다.

```bash
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data \
  --run-id walkthrough --created-at 2026-07-01T00:00:00Z --output out

diff -r out/walkthrough/data examples/guide-walkthrough/expected/data && echo IDENTICAL
```

데이터 파일은 바이트 단위까지 일치해야 합니다.
[결과 읽기](reading-results.md)에서 설명하는 `manifest.json`에는 실행 입력과 엔진 버전도 기록됩니다. 버전이 다르면 이 파일의 내용과 지문이 달라질 수 있습니다.

---

## 별도 프로젝트 만들기

위 예제와 별개로, `ohlryn init`은 합성 데이터를 담은 새 Git 저장소를 만들고 첫 커밋을 남깁니다.
Git에 이름과 이메일을 설정한 후 가상 환경을 켠 채 저장소 밖에서 실행하세요.

```bash
ohlryn init my-project
cd my-project
ohlryn backtest --config configs/crossover-spot.json --output runs --no-report
```

이 예제는 wheel에 포함된 파일을 사용합니다. 결과는 `artifact`에 표시된 폴더에 저장됩니다.

새 프로젝트에서 `uv sync`를 실행하면 프로젝트 전용 환경에 같은 Ohlryn 릴리스를 설치합니다.

## 소스가 필요한 작업

기여하거나 다른 저장소 예제를 실행하려면 위에서 받은 소스를 사용하세요. 소스에서 Python 패키지를 설치하려면 저장소 폴더에서 `python -m pip install -e .`을 실행하세요. Rust 백테스트에는 Rust 도구 모음과 Ohlryn 버전에 맞는 소스에서 빌드한 provider가 필요합니다. [Rust provider](../rust-providers.md) 문서를 참고하세요.
