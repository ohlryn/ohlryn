# 봇 배포하기

백테스트한 전략에서, 자기 화면과 자기 로그를 가진 프로세스가 서버에서 도는
데까지. 다른 레포는 필요하지 않다.

[라이브 거래](live-trading.md)가 이 앞 장이다. 라이브 실행이 무엇이고 그것을
오프라인으로 띄우는 법이 거기 있다. 이 장은 배포가 무엇으로 이루어지는지 —
문서 셋과, 그것을 쓰는 명령 둘이다.

## 먼저 있어야 할 것

- **오프라인 예제가 도는 상태.** [라이브 거래](live-trading.md)를 먼저 끝낸다.
  한 번도 조립된 적 없는 봇을 배포하는 것은 문제 둘을 한꺼번에 안는 일이다.
- **거래소 계좌와 API 키.** 읽기 전용으로 시작해도 된다. 주문 게이트는 기본으로
  닫혀 있고, 여는 것은 별도의 단계다.
- **`ssh` 로 들어갈 수 있는 서버.** `systemctl` 을 쓸 `sudo` 와, 그곳에 설치된
  엔진 — 매니페스트의 `servers.X.ohlryn` 이 가리키는 virtualenv 안이거나 서비스
  사용자의 `PATH` 위에. **그 환경이 당신 전략이 import 하는 것도 들고 있어야
  한다.** 배포는 워크스페이스를 싣지만 그 의존성을 설치하지 않는다 — 워크스페이스는
  당신 코드이고 그 요구사항을 말하는 것도 당신이다. 빠진 것은 계획의 확인 단계가
  재시작 전에 잡고 이름을 말한다: `did not import: ModuleNotFoundError: No module
  named 'x'`. 서버가 없어도 된다 — 마지막 절 전까지는 지금 타이핑하는 기계에서 전부
  된다.

## 문서 셋

배포는 파일 셋이고, 각자 질문 하나에 답한다:

| | 답하는 것 | 담는 것 |
|---|---|---|
| `strategy-run.jsonc` | **무엇을 거래하나** | `strategies`, `calendar`, `account`, `cost_model`, `data`, `execution_policy`, `mark_policy`, `liquidation_policy`, `workspace` |
| `live-a.jsonc` | **어느 계좌로** | `venue`, `runtime` |
| `ohlryn-deploy.jsonc` | **어디서, 누가 보나** | `servers`, `bots` |

첫 번째는 백테스트가 읽는 그 파일이다 — 사본이 아니라 같은 것. 그것이 나눈
이유다: 봇은 검증된 것을 거래한다. 검증된 것을 그대로 받으니까.

배치는 이렇게 한다:

```
~/trading/bot-a/            <- the bundle: everything shipped together
  ohlryn-deploy.jsonc
  strategy-run.jsonc
  live-a.jsonc
  workspace/
    strategies/
      momentum.py

/srv/ohlryn/bot-a/          <- the runtime directory: NOT in the bundle
  bot.log  trades.db  checkpoint.json  events.jsonl  live.lock
```

**런타임 디렉터리는 일부러 밖에 있다.** 원장과 체크포인트와 로그를 담고, 그것들은
릴리스를 넘어 살아남아야 한다. 번들은 릴리스마다 교체된다. 함께 두면 배포마다
원장이 새로 빈 채로 시작하고 — 그 배포가 왜 필요했는지 기록한 로그도 같이
사라진다. `runtime.directory` 가 절대 경로인 이유가 그것이고, `workspace` 가 상대
경로인 이유는 그것이 릴리스에 속하기 때문이다.

나머지는 자기를 이름 부른 파일을 기준으로 잡히므로, 번들은 어디에 체크아웃돼도
같은 번들이다.

### 전략 문서

백테스트한 그 문서다. 라이브 거래를 위해 더할 것이 없다:

```bash
ohlryn backtest --config strategy-run.jsonc
```

지금 `venue` 와 `runtime` 까지 적혀 있다면 그것은 한 문서짜리 봇이고, 그대로도
돈다 — [문서 하나, 또는 둘](live-trading.md#문서-하나-또는-둘)을 본다. 나누는
것이 전략 문서 하나를 여러 계좌에 쓰게 해 준다.

### 라이브 문서

어느 거래소, 어느 계좌, 프로세스가 잃어서는 안 되는 것을 어디에 두는지:

```jsonc
// live-a.jsonc
{
  "schema_version": 1,
  "venue": {
    "exchange": "binance",
    "market": "linear",
    "position_mode": "one-way",
    "credentials": {
      "api_key_env": "BOT_A_API_KEY",
      "secret_key_env": "BOT_A_SECRET_KEY"
    }
  },
  "runtime": {
    "directory": "/srv/ohlryn/bot-a",
    "tick_interval_seconds": 5,
    "orders": "disabled"
  }
}
```

**환경 변수 이름**을 말하고 값은 절대 담지 않는다. 비밀을 나르는 문서는 아무 데도
체크인할 수 없는 문서이고, 그렇게 아낀 필드 하나가 그 파일의 존재 이유를 앗아간다.

`orders` 는 봇을 한동안 지켜본 뒤까지 `disabled` 로 둔다. 여는 데는 이 필드 **와**
아직 일치하는 verified run 이 필요하다 — [주문 열기](live-trading.md#주문-열기)를
본다.

### 매니페스트

프로세스가 어디서 도는지, 누가 들여다볼 수 있는지:

```jsonc
// ohlryn-deploy.jsonc
{
  "schema_version": 1,
  "servers": {
    "trading1": {
      "host": "ops@10.0.1.20",
      "release_root": "/srv/ohlryn/releases",
      "service_user": "ohlryn",
      "ohlryn": "/srv/ohlryn/venv/bin/ohlryn"
    }
  },
  "bots": {
    "bot-a": {
      "config": "strategy-run.jsonc",
      "live": "live-a.jsonc",
      "server": "trading1",
      "serving": {
        "host": "0.0.0.0",
        "port": 8014,
        "allow_origins": ["http://10.0.1.20:5173"],
        "auth": { "username_env": "BOT_A_CONSOLE_USER", "password_env": "BOT_A_CONSOLE_PASSWORD" }
      },
      "logging": { "level": "INFO" },
      "env_files": ["/etc/ohlryn-bots/secrets/bot-a/0123...full-sha256....env"]
    },
    "here": {
      "config": "strategy-run.jsonc",
      "live": "live-a.jsonc",
      "serving": {
        "port": 8014,
        "auth": { "username_env": "BOT_A_CONSOLE_USER", "password_env": "BOT_A_CONSOLE_PASSWORD" }
      }
    }
  }
}
```

같은 두 문서 위에 항목 둘이다. 하나는 서버에, 하나는 `server` 가 아예 없어서 명령을
치는 곳에서 돈다. 네 번째 파일 없이 같은 계좌를 로컬에서 시험해 보는 방법이 그것이다.
필드별 설명은 [매니페스트 하나, 봇 여러 대](live-trading.md#매니페스트-하나-봇-여러-대)에 있다.

## 환경 파일

문서는 변수를 이름 부르고, 값은 무언가가 들고 있어야 한다. 서버에서 그것은 서비스
매니저이고, `env_files` 를 프로세스가 뜨기 **전에** 읽는다 — 그래서 프로세스는 그
파일을 열지 않는다.

봇마다 로컬 파일 하나를 번들 밖에 둔다:

```bash
BOT_A_API_KEY=...
BOT_A_SECRET_KEY=...
BOT_A_CONSOLE_USER=...
BOT_A_CONSOLE_PASSWORD=...
```

권한은 `0600` 으로 둔다. 관리형 배포는 선택한 봇의 파일만 복사한다. `env_files` 의
원격 경로에는 로컬 파일의 전체 SHA-256이 들어가므로 값을 바꾸면 새 불변 경로가
생긴다. 이전 유닛은 이전 경로를 그대로 가리켜 정확한 코드·환경 조합으로 복구할 수 있다.

지문을 계산한 뒤 그 전체 값을 원격 파일명에 넣는다:

```bash
chmod 0600 ~/.config/ohlryn/env/bot-a.env
sha256sum ~/.config/ohlryn/env/bot-a.env
```

`/etc/ohlryn-bots/secrets/bot-a` 같은 전용 상위 디렉터리를 사용한다. Ohlryn은
서비스 사용자 소유의 `0700` 디렉터리로 만들거나, 기존 디렉터리의 권한이나 소유자가
다르면 거부한다.

로컬 파일은 릴리스 번들에 들어가지 않는다. 값은 매니페스트, 유닛, 명령행, 계획 출력,
실행 영수증에도 들어가지 않는다.

로컬에서는 대신 셸에 export 한다.

## 먼저 여기서 돌린다

로컬 항목에는 서버도 ssh도 필요 없다:

```bash
export BOT_A_API_KEY=... BOT_A_SECRET_KEY=...
export BOT_A_CONSOLE_USER=operator BOT_A_CONSOLE_PASSWORD=...

ohlryn live doctor --deploy ohlryn-deploy.jsonc --bot here
```

`doctor` 는 프로세스가 첫 1초에 묻는 것에 답한다 — 문서 쌍이 풀리는지, 플러그인이
import 되는지, 자격 증명이 환경에 있는지, 주문 게이트가 열려 있는지 — 그리고 무엇도
열기 전에 멈춘다. 자격 증명 값은 어디에도 찍히지 않는다.

그다음 띄운다:

```bash
ohlryn live run --deploy ohlryn-deploy.jsonc --bot here
```

주문이 닫힌 채로 틱 간격마다 돌고, 런타임 디렉터리에 `bot.log` 를 쓰고, 8014 포트로
자기 API 를 서빙한다.

### 화면 열기

**봇은 API 를 서빙하고, 화면은 서빙하지 않는다.** 콘솔은 당신이 호스팅하는 별도
앱이고, 그 API 를 통해 봇 하나 또는 여러 대를 읽는다:

```bash
cd apps/console
npm install
npm run dev
```

봇마다 연결 하나를 등록한다: 표시 이름, 봇의 base URL(`http://127.0.0.1:8014`),
그리고 환경 파일에 든 Basic 자격 증명. URL 에는 스킴이 있어야 한다 —
`127.0.0.1:8014` 만으로는 URL 이 아니다.

`serving.allow_origins` 는 **콘솔이 서빙되는 origin** 이고 봇 자신의 주소가 아니다.
Vite 개발 서버는 `http://localhost:5173` 이므로 로컬 항목이 허용하는 것이 그것이고,
트레이딩 호스트에서 호스팅한 콘솔이면 `http://10.0.1.20:5173` 이다. 이것을 거꾸로
적는 것이 화면은 뜨는데 아무것도 답하지 않는 흔한 이유다.

## 그다음 서버에 올린다

```bash
ohlryn deploy --deploy ohlryn-deploy.jsonc --bot bot-a \
  --environment-file ~/.config/ohlryn/env/bot-a.env
```

짧은 계획을 찍고 서버에 접속하지 않는다. 봇, 유닛, 릴리스, 번들 지문, verified run
경로와 단계 순서를 읽는다. `<OHLRYN_ROOT>/deploy-records/`(로컬 기본값
`~/.local/share/ohlryn/deploy-records/`)의 JSON 영수증에는 계획 ID와 정확한 번들
파일 지문이 기록된다. 모든 명령이 필요하면 `--show-commands`를 추가한다. 맞아 보이면:

```bash
ohlryn deploy --deploy ohlryn-deploy.jsonc --bot bot-a \
  --environment-file ~/.config/ohlryn/env/bot-a.env --yes
```

이 명령은 완료 단계와 최종 상태를 담은 새 영수증을 만든다. 배포 성공이나 실패를
조사할 때 명령이 출력한 영수증 경로를 보관한다. 번들, 유닛, 목적지나 실제 명령이
바뀌면 계획 ID도 바뀐다. 관리형 환경 파일의 대상 경로와 SHA-256은 기록되지만 값은
기록되지 않는다. `--receipt-dir` 로 다른 로컬 이력 디렉터리를 선택할 수 있다.
영수증은 봇 문서의 run 경로를 기록하며, 서버의 `live doctor` 가 재시작 전에 그
artifact를 검사한다. 전략이나 설정이 바뀌면 이 일반 배포 명령을 쓰기 전에 일치하는
verified run을 생성하고 검토한다. 이 명령은 시장 데이터를 내려받지 않는다.

순서는 싣고, 확인하고, 재시작이다 — 옛 프로세스가 아직 도는 동안 `live doctor` 가 새
릴리스를 조립하므로, 버티지 못하는 번들이 멈춰 있는 봇이 되는 일이 없다. 각 단계가
무엇을 하는지는 [봇을 기계에 올리기](live-trading.md#봇을-기계에-올리기)에 있다.

계획이 수행하지 않고 거절하는 것 둘이 있다. `release_root` 는 절대 경로여야 하고
파일시스템 뿌리여서는 안 된다 — 계획이 그 아래에 디렉터리를 만들고 staging 하나를
`rm -rf` 로 지우므로, 상대 경로는 릴리스를 ssh 세션이 시작된 곳에 내리고 `/` 는
오타다. 그리고 배포되는 봇은 런타임 디렉터리를 번들 안에 둘 수 없다 — 릴리스가
번들을 교체하므로 원장과 로그가 배포마다 새로 시작한다. 번들 안으로 풀리는 것은
지금 앉아 있는 곳에서 도는 봇의 올바른 답이므로, 실려 가는 봇에만 거절한다.

첫 배포 전에 서버에 세 가지가 있어야 하고, 그것은 엔진이 만들 것이 아니다: ssh
사용자가 쓸 수 있는 `release_root`, `service_user` 가 쓸 수 있는 런타임 디렉터리,
그리고 제자리에 놓인 환경 파일. 나머지는 계획이 스스로 한다.

## 첫 배포 뒤

```bash
ssh ops@10.0.1.20 'systemctl status ohlryn-bot-a --no-pager'
ssh ops@10.0.1.20 'journalctl -u ohlryn-bot-a -n 50 --no-pager'
```

같은 줄이 런타임 디렉터리의 `bot.log` 에도 있고, 콘솔의 로그 화면이 읽는 것도
그것이다. 자격 증명은 양쪽에서 지워진다.

봇이 둘 이상 배포되면 매니페스트에 전부를 묻는다:

```bash
ohlryn live doctor --deploy ohlryn-deploy.jsonc
```

한 봇에게는 물을 수 없는 질문 하나가 그것이다 — 둘이 포트에서, 런타임
디렉터리에서, 또는 계좌에서 충돌하는가. 마지막이 가장 비싸다: 프로세스 잠금은
*디렉터리*를 지키므로, 디렉터리가 다르고 자격 증명이 같은 두 봇은 둘 다 뜨고 둘 다
주문장을 자기 것으로 믿는다.

## 다시 내기, 그리고 되돌리기

문서나 전략 파일을 바꾸고 다시 배포한다. 릴리스 디렉터리는 번들의 내용으로 이름
붙으므로 새 것이 생기고 옛 것은 그 자리에 남는다. 되돌리기는 이전 다이제스트를 낸
그 번들을 배포하는 것이다 — 파일이 곧 그 이름의 뜻이므로, 같은 내용은 같은 곳으로
발행된다.

옛 릴리스를 지우는 것은 아무도 하지 않는다. 작고(문서와 전략 소스), 자동 청소가
가져갔을 것이 바로 당신이 원할 그것이다.

### 이미 Ohlryn으로 실행 중인 봇을 이 배포 명령으로 옮기기

기존 Ohlryn 봇이 `ohlryn-bot-<name>.service`로 실행 중이라면 매니페스트에 그
유닛을 정확히 적는다. 첫 배포가 같은 계좌의 두 번째 프로세스를 시작하는 대신 기존
서비스를 교체한다.

```jsonc
"unit_name": "ohlryn-bot-bot-a.service"
```

`ohlryn-<name>.service`와 `ohlryn-bot-<name>.service`만 허용한다. 계획은 경쟁
유닛이 실행 중이거나 부팅 시 켜지도록 설정되어 있으면 먼저 거절한다. 새 번들을 싣고
선택한 서버 실행 파일로 `live doctor`를 수행한 뒤 이전 유닛을
`<unit>.before-<bundle-digest>`로 보관하고 그 유닛 하나만 재시작한다. 새 문서에서도
기존 `runtime.directory`, 계좌 자격 증명, 모니터 포트,
환경 파일을 보존한다. 레거시 writer와 DB를 옮기는 일은 별도 컷오버다.

전략이 workspace 옆의 Python 패키지를 import한다면 `bots.<name>.sources`에
파일이나 디렉터리를 적는다. 같은 번들 digest에 포함되고 배포된 프로세스의 import 경로에
놓인다.

```jsonc
"sources": ["consumer_package"]
```

소스 디렉터리에 로컬 캐시 같은 배포 제외 파일이 있다면 포함할 파일을 명시한다.

서버 실행 파일과 의존성은 선택한 정확한 릴리스 버전으로 미리 준비한다. `ohlryn
deploy`는 문서와 소스를 싣지만 Python 의존성은 설치하지 않는다. 실행 전 계획과
기존 실행 파일 경로를 확인해 수동 복귀 수단을 남기고, 봇을 하나씩 전환한다.
재시작 뒤에는 실제 거래소 포지션과 미체결 주문을 대조한다.

## reference를 계속 최신으로 유지하기

봇의 reference는 같은 backtest를 주기적으로 다시 돌린 결과다 — 그래야 실제 기록된
성과를 전략이 원래 냈어야 할 성과와 어긋남 없이 비교할 수 있다. 한 호스트에 여러
봇이 있어도 호출 한 번이면 release registry가 지금 active로 기록한 봇들을 전부
갱신한다:

```bash
ssh ops@10.0.1.20 ohlryn reference refresh-host
```

서버는 경로를 최대 하나(`root`, 기본값 `/var/lib/ohlryn` — Docker가 자기 이미지와
레이어를 호스트마다 정하게 하지 않고 `/var/lib/docker` 아래 두는 것과 같은 이유)만
선언한다 — `managed_root`(조립된 release, wheel, release registry),
`reference_root`(이 갱신 루프 자체의 산출물), 공유 시장 데이터 저장소는 전부 거기서
유도된다(`<root>/runtime`, `<root>/reference`, `<root>/data`). 원시 캔들과 funding은
`data` 아래에만, 봇별 reference 산출물은 `reference` 아래에만 둔다. 매니페스트가
경로를 더 이름 붙이지 않는다. 디스크 구성이 실제로 다른 서버만 `"root": "/srv/ohlryn"`처럼
한 번 선언하면 나머지는 그대로 따라가고, 매니페스트 없이 손으로 `refresh-host`를
돌릴 때도 `--root` 하나면 된다.

봇마다 독립적으로 갱신되므로 하나가 실패해도 나머지는 계속 진행되고, 실패나
스킵은 전부 공용 `notify` CLI로 알려진다 — 조용히 지나가면 "안 돌았다"와
"돌았는데 알릴 게 없었다"를 구분할 수 없기 때문이다.

이 호출은 crontab이 아니라 systemd timer로 주기 실행한다. 이 프로젝트의 봇
유닛도 이미 systemd service이고 `journalctl`이 이미 그 로그를 갖고 있으며,
timer는 "이게 실행됐는지, 다음은 언제인지"를 별도 조치 없이 바로 답해주지만
crontab 항목은 둘 다 따로 손봐야 답할 수 있다.

```bash
ohlryn reference install-timer \
  --deploy ohlryn-deploy.jsonc --server main --interval 15 --yes
```

이 명령은 `ohlryn-reference.service`(그 서버의 `root` 기준으로 `refresh-host`를
한 번 실행)와 `ohlryn-reference.timer`(15분마다, 그리고 부팅 15분 뒤에 실행)를
지정한 서버로 보내고 timer를 즉시 활성화한다. 다른 `--interval`로 다시 설치하면
스케줄이 그 자리에서 갱신된다 — 두 유닛 다 자체 상태를 갖지 않으므로 봇 자체의
service처럼 교체 전에 보존해야 할 것이 없다. `ohlryn reference uninstall-timer
--deploy ... --server ... --yes`는 두 유닛을 멈추고 제거한다.

기존 crontab 항목에서 이 timer로 옮기는 건 배포가 아니라 운영 전환이다: timer를
설치하고 최소 한 번은 정상 실행되는지(`systemctl status
ohlryn-reference.timer`와 서버의 `journalctl -u ohlryn-reference.service`)
확인한 뒤에만 기존 crontab 항목을 지운다 — 둘 다 남겨두면 같은 갱신이 동시에
두 번 돌 수 있다.
