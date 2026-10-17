# 콘솔을 브라우저로 확인하기

콘솔은 봇 접속(URL·ID·PW)을 브라우저 localStorage `bot-connections`에 두고, 요청마다 Basic 인증으로 보낸다. 라이브 봇에 지켜야 할 규칙은 루트 `AGENTS.md`가 소유한다. 공통 브라우저 규칙(세션 이름, 산출물 폴더, 서버 규칙)은 `browser-automation` skill을 따른다.

## 로그인 상태 파일

| 콘솔 주소 | 상태 파일 |
|---|---|
| `http://localhost:5173` (main 개발 서버) | `~/.config/playwright-state/ohlryn-console.json` |
| `http://127.0.0.1:5173` (worktree 개발 서버) | `~/.config/playwright-state/ohlryn-console-127.json` |

- localStorage는 origin별이다. 상태 파일을 만든 주소와 여는 주소가 같아야 봇이 보인다.
- 모니터의 Origin 허용 목록(deploy manifest의 `[monitor] allow_origin`)이 위 두 주소뿐이다. 다른 포트로 띄운 콘솔은 라이브 봇에 붙지 않는다. 그때는 worktree 서버를 `--host 127.0.0.1 --port 5173 --strictPort`로 띄우거나, 그 세션에서 mock·paper 봇을 직접 등록한다.

## 다시 만들기

이럴 때 다시 만든다: 봇이 추가·제거됐다, 비밀번호가 바뀌었다, 콘솔에 봇이 하나도 안 보인다(콘솔 저장 형식 변경 의심). 콘솔 저장 형식이 바뀌면 `scripts/console_state.py`를 같은 PR에서 고친다.

```bash
# main 개발 서버(localhost)용
python3 scripts/console_state.py --manifest <deploy.toml>

# worktree 개발 서버(127.0.0.1)용: 기본값이 아닌 origin은 --out이 필수다
python3 scripts/console_state.py --manifest <deploy.toml> \
  --origin http://127.0.0.1:5173 --out ~/.config/playwright-state/ohlryn-console-127.json
```

- `<deploy.toml>`은 라이브 봇을 선언한 deploy manifest다. `--manifest` 대신 환경 변수 `OHLRYN_DEPLOY_MANIFEST`로도 준다. 기본값은 없다. 경로를 모르면 사용자에게 묻는다.
- 봇마다 인증 GET(`/api/v1/snapshot`)이 200이어야 파일을 쓴다. 하나라도 실패하면 쓰지 않으니, 실패한 봇 이름을 사용자에게 보고한다.
- 출력은 봇 이름·서버·URL·상태 코드뿐이다. 서버에 SSH로 접속하지 않는다(호스트 주소는 `ssh -G`로만 푼다).
- 시험으로 만들 때는 `--out`을 repo 밖 임시 경로로 주고 끝나면 지운다. 실제 상태 파일을 덮어쓰지 않는다.
- 파일은 0600, 디렉터리는 0700이다. repo에 넣지 않는다.

## 여는 순서

1. 개발 서버가 떠 있는지 본다: `curl -s -o /dev/null -w '%{http_code}' http://localhost:5173/`. 없으면 `browser-automation`의 서버 규칙을 따른다.
2. `PLAYWRIGHT_MCP_OUTPUT_DIR=<산출물 폴더> playwright-cli -s=<이름> open`
3. `playwright-cli -s=<이름> state-load ~/.config/playwright-state/ohlryn-console.json`
4. `playwright-cli -s=<이름> goto http://localhost:5173/`
5. 대시보드의 봇 카드 수가 deploy manifest의 봇 수와 같은지 본다. 카드가 하나도 없으면 상태 파일을 다시 만든다. 스냅숏 ref는 다시 그려지면 바뀐다(`e12` → `f1e12`). 새로고침 뒤에는 snapshot을 다시 찍는다.

## 봇 상태만 필요할 때

화면이 아니라 봇 상태 값만 필요하면 브라우저 대신 모니터 API를 쓰는 편이 가볍다. 이 문서의 범위가 아니다.
