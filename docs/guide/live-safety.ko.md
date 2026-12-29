---
title: "주문 권한과 안전 제어"
section: "실거래와 운영"
purpose: "실계좌 주문을 허용하는 조건과 신규 진입이 중단되는 원인, 재개 절차를 확인합니다."
---

# 주문 권한과 안전 제어

## 주문을 허용하기 전 확인 사항

!!! warning "먼저 주문이 어디로 전달되는지 확인하세요"

    실계좌에서 주문을 허용하면 실제 거래가 일어날 수 있습니다. 체결을 연습하려면 먼저
    [모의 계좌](paper-trading.md)를 설정하세요. 두 모드 모두 주문 허용 설정과
    모든 전략의 검증 기록을 확인합니다.

**1. 봇 설정에서 주문을 허용합니다.**

```jsonc
{
  "runtime": {
    "orders": "enabled"
  }
}
```

명령줄에서 주문을 다시 허용할 필요는 없습니다.

**2. 각 전략이 검증을 마친 실행과 일치하는지 확인합니다.**

```jsonc
{
  "strategies": [
    {"id": "momentum", "live": {"verified_run": "runs/run-1b982bb3"}}
  ]
}
```

이미 만든 백테스트 실행 디렉터리다. 조립 시 manifest의 엔진 version 문자열과
전략 source digest를 대조한다. resolved `spec` object가 있으면 strategy params,
종목별 params, inline schedule, 고정 historical instruments, timeframe, 보조 봉·이력 예산·event timing, calendar도
비교한다.

이 검사 항목이 다르면 시작을 거부한다. selector-only 전략은 비교할 고정 목록이
없으므로 selector의 membership 정책(historical 종목을 정하지 않는 `refresh_interval_seconds`를
뺀 모든 필드)을 대신 비교한다. 따라서 고정 목록 run은 selector-only 문서를 검증하지 못하고,
그 반대도 마찬가지다.

계산한 fingerprint component를 **전부 대조하는 것은 아니다.** margin과
live 갱신 주기·order-policy 선언은 저장된 run과 비교하지 않으며, 계산한 semantic
aggregate도 저장 aggregate와 대조하지 않는다. resolved `spec` object가 없는
manifest는 거부하므로 봇 문서를 다시 backtest해야 한다.

현재 backtest artifact를
사용하고 나머지 입력은 명시적으로 검토해야 한다. `live doctor`가 fingerprint를
계산했다는 사실은 모든 component를 대조했다는 증거가 아니다.

**모든 전략**을 확인하세요. 전체 검증에는 실행 결과, 엔진 빌드 기록(build receipt), 검증 기록이 필요합니다.

봉인된 `candidate.json`과 원본 run manifest는 대상의 엔진·전략 소스·문서·의존성 lock과 설치·import 영수증을 실행에 연결한다.
대상 의존성으로 전체 백테스트를 했는지, 운영자의 검증이 타당했는지, 실행과 계좌가 일치하는지는 증명하지 않는다. 영수증 없는 기존 `verified_run`은
운영자의 선택이다. `live doctor`가 출력하는 두 목록에서 확인 범위를 본다.

[백테스트 없이 봉인한](deploying.md#백테스트-없이-봉인하기) 후보로 배포한 봇은 비교할 실행이 없다. 대신 시작할 때마다
설치된 릴리스 전체를 봉인된 후보와 비교하고, 다르면 주문을 열지 않는다.

!!! warning "거래소가 제공한다면 testnet에서 리허설하라"

    `venue.testnet`은 실행이 리허설 endpoint를 원한다고 말하는 방법이다.

    ```jsonc
    {"venue": {"testnet": true}}
    ```

    이 패키지가 제공하는 커넥터 중 Binance USDⓈ-M은 리허설 endpoint를
    발행하고 Bybit V5는 발행하지 않는다. 그래서 Bybit 리허설에는 직접 만든
    `connector` plugin이 필요하다.

    `live doctor`는 셋 중 무엇이 일어났는지 별도 줄로 말한다. testnet을
    요구하지 않았거나, 요구했고 커넥터가 그 위에 있다고 **확인**했거나,
    요구했지만 커넥터가 어느 endpoint를 썼는지 말하지 않는다. 세 번째는
    믿고 쓸 리허설이 아니다 — 임의 키워드를 받는 커넥터는 `testnet`을 받아
    무시할 수 있다. 인자 자체를 받을 수 없는 커넥터와, 받고서 testnet이
    아니라고 보고하는 커넥터는 둘 다 그 자리에서 거부된다.

먼저 `ohlryn live doctor --config bot.jsonc`를 실행하라. 아무것도 열지 않고 두
게이트를 모두 수행한 뒤 무엇을 증명했는지 보고한다. `ohlryn live run`에는
두 번째 주문 활성 flag가 없다. `runtime.orders`가 배포의 지속 의도이고,
verified-run 대조가 수정된 전략 의미를 거래하지 못하게 하는 독립 증거다.

!!! danger "이 지점을 넘으면 주문이 실계좌에 닿는다"

    두 관문을 모두 통과하면 `ohlryn live run`은 bot이 해석한 credential의 계좌에
    주문을 내고 취소한다. 첫 실행 전에 확인하라. 계좌가 의도한 그 계좌인지,
    설정이 서술하는 종목과 수량이 맞는지, `live doctor`를 돌려
    모든 줄을 읽었는지, 그리고 다른 전략의 checkpoint가 남지 않은 runtime
    디렉터리에서 시작하는지. 아래 절차로 그 runtime의 safety state도 명시적으로
    초기화하라. `runtime.orders: "enabled"`가 대신 초기화해 주지 않는다.

## 실행 중 안전 제어

운영 중 문제가 생기면 신규 진입과 보유 수량 증가를 차단할 수 있습니다.
이 기능으로 주문 권한을 새로 부여하거나 전략의 주문 수량 규칙을 바꿀 수는 없습니다.
엔진은 **전략별 보유량**을 기준으로 청산 여부를 판단합니다. 거래소의
`reduce-only`는 **계좌 전체의 순포지션**을 기준으로 합니다.
[공유 계좌의 주문 처리](live-protection.md#공유-계좌의-잔고와-주문-대조)를 확인하세요.

진입 잠금 상태는 운영자 명령과 주문을 기록하는 실행 장부에 저장됩니다.
장부에는 스키마 버전, 변경할 때마다 증가하는 일련번호, 현재 상태(`running` 또는
`entry-halted`), 사고 ID, 발생 시각, 원인, 출처, 공개 가능한 사유가 남습니다.

`entry-halted`는 재시작 후에도 유지되며 전략의 첫 판단 전에 적용됩니다.
상태가 없거나 읽을 수 없거나 손상된 경우에도 진입을 차단합니다. 자동으로 `running`으로 바뀌지 않습니다.

`safety.lock`은 주문을 허용하는 시점부터 거래소가 응답할 때까지 잠금을 유지합니다.
이미 허용한 주문을 보내는 동안 진입 중단 처리가 먼저 끝나는 일을 막기 위해서입니다.
SQLite 쓰기 잠금을 대신 사용하면 거래소 응답을 기다리면서 체결을 기록할 수 없습니다.
잠금 파일은 내용이 없는 0바이트 파일이며 소유자만 읽고 쓸 수 있습니다(`0600`).

새 실행 폴더의 초기 사고 ID는 `uninitialized`입니다. 상태를 확인한 뒤 첫 실행을 허용할 때만
아래 두 번째 명령으로 `running` 상태로 전환하세요.

```bash
ohlryn live safety status --config bot.jsonc
ohlryn live safety re-arm --config bot.jsonc --incident-id uninitialized
```

`ohlryn deploy apply`로 배포한 봇은 둘 다 필요 없다. 봇을 시작하는 apply가 한 번도 켜진
적 없는 runtime 디렉터리를 켜고, 그것만 켠다([배포](deploying.md#candidate-빌드와-배포)).

관측 화면에 공개해도 되는 reason으로 로컬 halt를 건다.

```bash
ohlryn live safety halt --config bot.jsonc --reason "account observation degraded"
ohlryn live safety status --config bot.jsonc
ohlryn live safety re-arm --config bot.jsonc --incident-id <current-incident-id>
```

`re-arm`은 `status`가 지금 보여 주는 정확한 incident를 지정해야 한다. 새 halt마다
새 incident와 revision이 생기므로 오래된 복구 명령은 더 최근 incident를 지우지
못한다. corrupt·unreadable 문서는 이 CLI가 re-arm하거나 덮어쓰지
않는다. 손상 artifact를 보존·진단한 뒤 의도적으로 격리하면 `status`가 다시
`uninitialized`를 보고하고 위 초기화 명령을 쓸 수 있다.

`entry-halted`는 전략 위험을 늘리는 `SubmitOrder`(`INCREASE`)만 막습니다.

- 전략 판단, 계좌·주문·체결 대조, 관측, `CancelOrder`, `DECREASE`와 보호 주문은 계속됩니다.
- 중단 즉시, 그리고 매 시작 시 Ohlryn이 관리하는 미완료 증가 주문만 취소합니다. 외부 주문과 포지션은 건드리지 않습니다. 분류는 전략의 위험 변화가 기준입니다. 단방향 전략 축소는 일반 주문이며 계좌 보호 주문에만 `reduceOnly`를 설정합니다.
- 중단과 제출은 같은 잠금을 씁니다. 중단이 먼저면 제출할 수 없습니다. 제출이 먼저면 거래소 응답까지 기다리고 다음 확인 때 취소합니다. **이미 전송한 주문은 취소 전에 체결될 수 있습니다.**

실행 중인 봇은 `api.json`에 API 주소를 기록합니다. `ohlryn live safety halt`와 `re-arm`은 운영자 인증(기본 `WEB_USERNAME`, `WEB_PASSWORD`)을 사용합니다.

| 봇 상태 | `halt` | `re-arm` |
| --- | --- | --- |
| 실행 중 | 봇 API로 중단 | 봇 API로 재개 |
| 실행 중이나 인증·연결·요청 실패 | 원장에 직접 기록하고 알립니다. 30초 안에 반영합니다. | 실패. 원장에 직접 쓰지 않습니다. |
| 종료 | 원장에 기록하고 다음 시작에 반영 | 원장에 기록하고 다음 시작에 반영 |

자동 trip은 양의 threshold를 명시했을 때만 존재한다.

```jsonc
{
  "runtime": {
    "safety": {
      "account_observation_failure_threshold": 3,
      "order_command_refusal_threshold": 2
    }
  }
}
```

account-observation 성공은 account streak만 reset한다. 성공적으로 route된 order
command는 command-refusal streak만 reset한다. threshold trip은 latch되고 자동
re-arm되지 않는다. threshold를 생략하면 그 trigger는 꺼지며 숨은 기본값은 없다.
external/unmanaged 주문, external/manual position, ledger와 venue의 reconciliation
mismatch는 advisory evidence일 뿐이다. safety-control을 trip하거나 판단을 멈추거나
거래를 막거나 shared-account state 변경 권한을 만들지 않는다.

읽기 전용 observation v1 snapshot은 public safety state, artifact status, revision,
incident와 reason을 bot별 server URL의 `/api/v1/snapshot`에 노출한다. combined
revision에도 safety 변경이 반영된다. server에는 halt·re-arm
route가 없다. config와 runtime 디렉터리에 접근하는 로컬 CLI만 mutation authority다.

이 pre-release contract는 required top-level `safety` projection과 `revision`의 safety
component를 추가하면서 의도적으로 `api_version: "v1"`을 유지한다. strict v1
consumer는 이 release와 함께 갱신해야 하며 검증된 example이 compatibility fixture다.
이후 incompatible shape는 새 API version을 요구한다.

## 문제 해결

| 보이는 것 | 무슨 뜻인가 |
|---|---|
| `another process already owns this runtime directory` | 다른 프로세스가 runtime lock을 보유하고 있다. 소유 프로세스를 확인하고 정상 종료한 뒤 같은 runtime 디렉터리와 원장으로 재시작하라. 같은 봇/계좌에서 `--runtime-dir`로 우회하면 기존 checkpoint 없이 두 번째 writer를 띄울 수 있다. POSIX에서는 프로세스 종료 시 lock이 해제되므로 lock 파일이 남았다는 사실만으로 잠금 상태를 판정하지 않는다 |
| `these environment variables are unset or empty` | venue credential이 가리키는 것을 배포가 내보내지 않았다. 메시지는 변수 이름만 말하고 값은 말하지 않는다 |
| `declares behaviour the live driver does not run` | 전략이 이번 릴리스가 라이브로 구동할 수 없는 콜백을 쓴다. 메시지가 각각의 이름과 이유를 든다 |
| `bot config strategy id must be a non-empty string` | inline 전략마다 stable `id`와 workspace에서 선택할 `class_name`이 필요하다 |
| `unknown strategy ... field: config` | 외부 strategy-config 참조는 철회됐다. `strategies[]` 안에 항목을 직접 서술하라 |
| `must be spelled 'module.path:attribute'` | plugin 참조에 attribute 쪽이 없다 |
| `was verified by Ohlryn <version> and this is Ohlryn <version>` | 가리킨 run이 다른 엔진에서 나왔다. 이 엔진으로 다시 검증하거나 그 run의 엔진을 사용하라 |
| `orders a read-only run cannot manage` | checkpoint에 살아 있는 주문이 있는데 이 실행은 취소할 수 없다. 주문이 활성화된 실행이 그 디렉터리를 넘겨받기 전까지 타임아웃이 구동되지 않는다 |
| `state: entry-halted` | 신규 노출이 차단됐다. artifact status, reason, current incident id를 읽고 원인을 해결한 뒤 그 incident를 정확히 지정해 re-arm하라 |
| `artifact: corrupt`, `unreadable` | 신규 노출은 fail-closed이고 CLI는 문서를 `running`으로 고치지 않는다. 보존·진단 뒤 의도적으로 격리하라 |
| `strategy <id> failed to decide (candle)` | 당신의 전략이 예외를 냈다. 그 전략의 이번 봉 판단은 잃었고 봉 안에서 다시 묻는다. 같은 round의 다른 전략 판단과 주문은 계속됐으며 traceback은 진단 스트림에 있다 |
| `internal sweep: ... was due and had no timer` | 30초 내부 점검이 타이머가 있어야 했는데 없던 항목을 찾아 실행했다. 잃은 것은 없지만 스케줄 결함이므로 그 로그 줄과 함께 보고할 가치가 있다 |
| `<command> was refused` | coordinator나 거래소가 주문 명령을 거절했다 — 만료된 키, IP 차단, 부족한 증거금, 중복 id. 실행은 계속되고 **종료 코드는 0이 아니다.** 모든 명령이 거부된 실행이 조용한 실행과 똑같이 보이면 안 되기 때문이다 |
| `publishes no testnet endpoint to ask for` | 그 인자를 받을 수 없는 커넥터에 `venue.testnet`을 요구했다. 리허설 endpoint가 있는 커넥터를 가져와라 — 그 줄을 빼면 실행이 실계좌 endpoint로 간다 |
| `accepted venue.testnet and reports it is not on a testnet endpoint` | 커넥터가 인자를 받고 반영하지 않았다. 당신이 우회할 것이 아니라 그 커넥터가 고칠 결함이다 |

진단은 stderr로, 결과는 stdout으로 나간다. 서비스가 둘을 따로 담을 수 있다.
