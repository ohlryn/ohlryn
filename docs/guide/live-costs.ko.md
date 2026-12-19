---
title: "거래 비용과 검증 범위"
section: "실거래와 운영"
purpose: "수수료와 펀딩비를 거래소 기록과 대조하고 검증 결과가 보장하는 범위를 확인합니다."
---

# 거래 비용과 검증 범위

## 거래소 장부와 비용 대조

실행 디렉터리의 SQLite 데이터베이스에는 중복 기록을 방지하는 비용 장부(`cost_ledger`),
재시작 후에도 이어지는 수수료 조회 작업, 펀딩비 조회 위치와 상태가 저장됩니다.
엔진은 관리 주문의 최종 체결과 수수료 조회 요청을 한 번에 기록합니다.
주문과 전략 처리는 REST 조회가 끝날 때까지 기다리지 않습니다. 스트림으로 받은
수수료는 나중에 대조할 잠정치입니다.

`Trade.fees`, `funding_fee`와 주문별 수수료는 거래소의 체결·수입 장부에서 다시 계산합니다.
확정 수수료가 0인 경우도 포함합니다. 정산 통화와 다른 자산으로 낸 수수료는 별도로 보존하며,
서로 다른 단위의 금액을 합산하지 않고 해당 값을 `unavailable`로 표시합니다.

Commission은 이 runtime의 Ohlryn order가 소유한 venue order id와 일치할 때만
귀속한다. Funding은 window마다 account-wide로 한 번 수집하고, settlement를 포함하는
Ohlryn trade가 정확히 하나이며 settlement 전후 durable account snapshot의 external
residual이 모두 0이고 각각 settlement에서 5분 이내일 때만 투영한다.

나머지는
`unmatched` 또는 `orphan`으로 남기며
비례·모델 배분하지 않는다. runtime directory는 배포 정책상 한 계좌에 묶이므로 다른
계좌에 그 DB를 재사용하지 않는다.

비용 조회보다 주문과 계좌 복구가 우선입니다. 수수료 조회는 동시 요청과 시간을 제한하고 재시도 간격을 늘립니다. 펀딩은 주기마다 계좌 전체를 한 번 조회하며 미지원 시에만 종목별로 조회합니다. 요청 한도를 넘으면 최소 15분 뒤 재시도합니다.

`evidence.costs`에서 `pending`, `failed`, `unavailable`, `unmatched`, `orphan`, `last_success_at`을 확인하세요. 모든 관련 주문을 확인해야 `actual_fee`가 확정됩니다. 대기·실패·이력 누락은 사유와 함께 미확인으로 표시합니다.

과거 보정은 offline이며 기본이 dry-run이다.

```bash
.venv/bin/python scripts/backfill_live_costs.py \
  --config bot.jsonc --start 2026-08-01T00:00:00Z --end 2026-08-29T00:00:00Z

.venv/bin/python scripts/backfill_live_costs.py \
  --config bot.jsonc --start 2026-08-01T00:00:00Z --end 2026-08-29T00:00:00Z --apply
```

script는 같은 `live.lock`을 잡으므로 live runtime과 경쟁하면 거부된다. 기본 1.5초
request pacing으로 window pagination한다. `--apply`는 writable store를 열기 전에
timestamp SQLite backup을 만들고 같은 ledger/projection 경로를 쓴다.

현재 공식
retention은 Binance USD-M income/user trade 최근 3개월, Bybit V5 execution/transaction
log 2년으로 다루며, 그보다 오래된 range는 추정하지 않고 unavailable로 보고한다.

## 검증의 범위와 한계

실행 검증을 통과해도 다음 항목까지 확인된 것은 아닙니다. 실계좌 연결 전에 해당 조건을 따로 점검하세요.

- **`verified_run` 대조는 완전한 projection preflight가 아니다.** 엔진 version
  문자열(있으면 build attestation 또는 sealed `candidate.json` evidence 포함)과 전략
  source digest를 확인하고, resolved `spec`을 요구해 params·종목별 params·schedule·
  고정 historical 종목(selector-only 전략은 membership 정책)·data requirements·calendar를
  대조한다. margin·live 갱신 주기·order policy·semantic aggregate는 대조하지 않는다. `spec`이 없는
  manifest는 거부한다.
- **어떤 필드도 계좌를 이름 붙이지 않는다.** 따라서 이 gate는 실행을 의도한
  계좌에 묶지 않는다. `verified_run`은 기존 backtest 디렉터리를 가리키며 별도로
  생성할 lock 문서는 없다. 검증 verdict와 비교하지 않는 입력의 확인은 운영자
  책임이다.
- **읽기 전용 실행은 체결을 관측하지만 아무것도 구동하지 않는다.** 복구한
  주문에 대해 거래소가 보고하는 것을 반영하므로 checkpoint와 이벤트 로그는
  정직하게 유지된다. 하지만 주문이 활성화된 실행이 runtime 디렉터리를
  넘겨받기 전까지 타임아웃도 만료되지 않고 취소도 요청되지 않는다. 그
  정직함의 대가는 점검 시각이 올 때마다 열린 주문 하나당 거래소 읽기 한 번이고
  backoff는 없다. 붐비는 주문 장부 위에 오래 띄워 두면 실제 요청 예산을 쓴다.
- **계좌 evidence는 자기 시계로 돈다.** runtime 외부 활동을 정적인
  계좌로 오해하지 않도록 모든 실행은 startup에 한 번, 그 뒤로는
  `account_audit_interval_seconds`마다 connector의 `get_positions`를 부른다.
  `get_open_orders`는 정상 주문 스트림이 없을 때 같은 주기로, 있으면
  `stream_safety_net_seconds`마다 부른다. connector는 `get_open_orders`를 일반·조건부 주문
  endpoint로 나눠 호출할 수 있다. 주문 스트림이 재연결되면 주기를 기다리지 않고
  즉시 감사한다 — 끊긴 소켓이 남긴 구간이 정확히 폴링이 존재하는 이유다. 이
  read들은 transport의 rate-limit 재시도 없이 나간다. 그래서 거래소가 붐비면
  일정이 아니라 감사 한 번을 잃는다. 요청 빈도를 이유로 한 첫 거부는 1 분 쉬게 하고
  account-observation threshold 에 세는 대신 로그로 남지만, 그 다음 window 가 부른
  거부는 센다.
- **요구한 testnet이 언제나 받은 testnet은 아니다.** 임의 키워드를 받는
  커넥터는 그 요구를 삼킬 수 있다. `live doctor`가 확인된 것과 확인되지 않은
  것을 구분하니, 확인되지 않은 것은 모르는 것으로 다뤄라.
- **연속 실패에 따른 자동 중단은 선택 사항입니다.** [봇 설정](live-configuration.md)에서
  계좌 조회 실패 또는 주문 거부 횟수 기준을 지정한 경우에만 해당 조건으로 진입을 중단합니다.
  기준이 없어도 거부 횟수는 기록하며 종료 코드에 반영합니다.
- **오프라인 예제는 교육용 fixture이지 paper 거래소가 아니다.** 시장도, 지연도,
  거부도 없다. 그것을 상대로 한 실행은 이 패키지에 대한 증거이지 전략에 대한
  증거가 아니다.
- **오프라인 테스트는 production readiness를 증명하지 않는다.** 제한된 mainnet
  canary는 기록된 revision·venue·실행 경로만 뒷받침한다. 장시간 websocket 복구,
  rate-limit 동작, 모든 체결·취소 경합을 증명하지 않으므로 배포별 운영 evidence를
  별도로 보존해야 한다.
- **주문 없는 실행은 사이징을 증명하지 않는다.** 무엇을 요청했을지를 증명할
  뿐, 거래소가 그것을 받아들였을지는 증명하지 않는다. driver는 계약 승수 1로
  수량을 계산한다. USDⓈ 마진 무기한 계약에는 맞는 값이지만 종목 registry에서
  읽어 온 값은 아니다.
- **읽기 전용 실행은 거래소 leverage나 margin mode를 설정하지 않는다.** 주문
  활성 실행은 복구와 첫 판단 전에 margin mode를 보장한 뒤 leverage를 설정한다.
  Bybit은 계정 mode를 확인만 하며, 불일치하거나 확인할 수 없으면 startup을
  거부한다. 계정 mode를 자동으로 바꾸지는 않는다.
- **시뮬레이션 체결은 즉시이고 실제 체결은 그렇지 않다.** 백테스트 캔들 하나
  안에서 열고 닫혔을 결정은 여기서는 열리고, 닫을 포지션이 생긴 뒤의 다음
  봉에서 닫힌다.
- **`live.safety_limits`는 주문 상한이지 circuit breaker가 아니다.**
  `max_notional`·`max_open_positions`는 노출 증가 주문을 거부하고 durable limit
  evidence를 올린다. 프로세스를 멈추거나 거부 임계값을 정하거나 별도
  safety-control mechanism을 대신하지는 않는다.
- **거래소가 거부한 주문은 그 캔들에서 다시 시도되지 않는다.** coordinator는
  거래소를 부르기 전에 주문을 등록하므로, 증거금 부족·수량 단위 오류·rate
  limit 같은 거부는 등록된 id를 남기고 driver는 그것을 알아보고 넘어간다.
  실행은 거부를 세어 non-zero로 끝내며, 다음 캔들이 닫히기 전에는 다시
  결정하지 않는다.
- **실행이 열지 않은 포지션은 채택하지도, 교정하지도 않는다.** 각 전략의 포지션은
  자기 체결이 만든 것이므로, 어느 전략도 설명하지 못하는 거래소 보유분은 합과
  거래소 사이의 불일치로 드러난다. 실행은 startup과 runtime 변경 때 그것을
  보고한다. 불일치는 판단이나 위험을 줄이는 주문을 막지 않고, 전체 대조가 건 보류는 이후 조회에서 맞을
  때까지 그 symbol의 노출 증가 주문만 보류한다 — 거래소 숫자를 채택하면
  남의 포지션을 다음에 건드린 전략에 귀속시키게 되고, 덮어쓰면 존재하지 않는
  장부로 거래하게 된다. 계좌 주문 이력이 Ohlryn 밖에서 낸 것으로 보여 주는 체결은
  운영자 자신의 수동 보유분이 되며, 그것은 어떤 전략의 것도 아니다. 그런 체결이 없는
  차이는 운영자가 직접 등록할 수 있다.
- **거래소 비용 history에는 단단한 경계가 있다.** worker나 backfill은 거래소가 더
  이상 제공하지 않는 row를 복원할 수 없다. 그 범위는 simulation rate로 채우지 않고
  unavailable로 남긴다.
- **`required_history_bars`는 두 모드가 함께 읽는 전략 설정이다.** scalar는 선언된 모든
  timeframe의 같은 budget map으로 normalize된다. map은 primary와 모든 informative
  timeframe을 정확히 한 번씩 가져야 하며, 빠진 key와 무관한 key는 connector를 열기
  전에 loader가 거부한다. JSON Schema는 map의 key/value shape를 검증하고, 표준 JSON
  Schema가 sibling value를 참조할 수 없어 이 cross-field equality는 loader가 소유한다.
  driver는 각 series를 독립적으로 fetch·retain하고 한 요청보다 큰 budget은 venue-safe
  page로 나눠 읽어 선언된 closed candle
  수를 유지하고, 거래소 경계의 진행 중 candle
  하나만 추가로 허용한다. 이 budget은 series의 **첫** 읽기가 치르는 값이다.
  그 뒤의 모든 읽기는 마감된 구간만 요청하므로, 오래 사는 실행은 선언한 창을
  series마다 한 번 치르지 판단마다 치르지 않는다.
  첫 캔들부터 시작하는 백테스트는 그와 무관하게 실행 창 전체를 걷는다. 그래서
  전략의 실제 lookback보다 작게 선언된 깊이는 라이브에서만, 또는 무포지션 시점에서
  재시작한 reference처럼 늦게 시작하는 백테스트에서만 지표를 비워 둘 수 있다.
  `live doctor`가 해석된 모든 budget을 찍으므로 series별 가장 긴 창과 대조하라.
  `live` 안에 쓰면 옮겨 간 위치를 알려 주며 거부한다.
- **calendar를 적용하며, 전략 설정 자신의 것이다.** 백테스트가 쓰는 것과 같은
  함수로 선언된 세션 안으로 캔들을 거르고, 그 calendar가 닫혀 있는 동안에는
  주문을 보내지 않는다. 두 선언을 대조할 필요는 **없다** — calendar는 두 모드가 함께
  읽는 단일 전략 문서에 있고, 주문 활성 실행은 verified run의 resolved spec과 다르면
  거부한다(읽기 전용 실행은 이 비교를 하지 않는다).

배포는 `live run`이 아니라 `ohlryn deploy plan|apply|history`와 `ohlryn rollback`이
실행한다.
