# 백테스트 가이드

전략 하나를 설치부터 결과 해석까지 순서대로 따라갑니다. 위에서부터 읽으면
하나의 런이 이어집니다 — [설치와 첫 실행](installation.md)에서 돌린 런을,
[config](configuration.md)에서 그 설정으로, [전략 작성](writing-a-strategy.md)에서
그 전략으로, [결과 읽기](reading-results.md)에서 그 결과로 읽습니다.

| 장 | 다루는 것 |
|---|---|
| [설치와 첫 실행](installation.md) | 설치, `doctor`, 예제를 그대로 돌리기, 재현 확인 |
| [config가 진술하는 것](configuration.md) | 필수 필드와 기본값, 계좌·비용·캘린더, 입력 위치 |
| [전략 작성](writing-a-strategy.md) | `IStrategy` 콜백이 언제 무엇을 받는가, 파라미터, capability |
| [데이터 준비](data.md) | 파일 경로 조립 규칙, 컬럼, 런 구간, 캘린더, 가격이 아닌 시리즈 |
| [결과 읽기](reading-results.md) | 아티팩트 데이터셋, manifest 지문, 리포트, `unavailable`의 의미 |
| [파라미터 스케줄](parameter-schedule.md) | 워크포워드 구간 선언과 실행 |
| [막히는 지점 진단](troubleshooting.md) | 돌리지 않고 물어보기, 거부 문구별 원인 |

기본값으로 충분하지 않을 때:

| | |
|---|---|
| [고급 설정](advanced.md) | 선택적인 계좌 제약·전략 override·schedule, policy 선택이 바꾸는 것 |

## 예제

가이드는 처음부터 끝까지 `examples/guide-walkthrough` 하나를 씁니다. 일봉 180개에
종목 2개·전략 2개짜리로, 이 문서가 다루는 것을 전부 담고 있습니다.

## 아직 다루지 않는 것

이 가이드는 live account access나 end-to-end live strategy 실행을 다루지 않습니다.
Ohlryn에는 이제 Binance USDⓈ-M connector가 있지만 이는 connector access이지 live
engine·position manager·scheduler가 아닙니다. [Live exchange access](../live-exchange.md)를
참고하세요. 배포와 모니터링에는 아직 실행 가능한 guide 경로가 없습니다. 백테스트는
읽을 캔들을 받아오는 것까지 처음부터 끝까지 다룹니다 — [데이터 준비](data.md)를 보세요.

## 더 정확한 규칙이 필요할 때

필드별 허용값, 수치 규칙, 경계 조건은 [계약 문서](../index.md)에 있습니다.
