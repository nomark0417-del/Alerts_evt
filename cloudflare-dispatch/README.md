# 07:12 KST 정시 발송 트리거 (Cloudflare Worker)

GitHub Actions의 `schedule`은 실행이 수십 분~수 시간 밀립니다. 이 저장소의 아침 브리핑은 07:12 KST를
노리고 있지만 실제로는 **10:13~13:14 KST**에 실행됐습니다(2026-12-21~12-30 실측). 반면
`workflow_dispatch`는 분 단위로 정시 실행되는 것이 확인되어, **Cloudflare Worker cron이 07:12 KST(UTC 22:12)에
`daily_report.yml`의 `workflow_dispatch`를 호출**하도록 만든 경량 트리거입니다.

```
Cloudflare Worker cron  (UTC 12 22 * * SUN-FRI = KST 월~토 07:12)
        │  POST /repos/nomark0417-del/Alerts_evt/actions/workflows/daily_report.yml/dispatches
        ▼
GitHub Actions workflow_dispatch  →  main.py → 텔레그램 + Gmail 발송
```

## 1. GitHub 토큰 만들기

1. https://github.com/settings/personal-access-tokens/new
2. **Repository access**: `Only select repositories` → `nomark0417-del/Alerts_evt`
3. **Permissions → Repository permissions → Actions: Read and write** (이것만 필요, 나머지는 그대로)
4. 만료일을 정해 발급하고 값을 복사 (한 번만 보임)

## 2. 배포

PowerShell 기준입니다(이 저장소의 다른 스크립트와 동일).

```powershell
cd cloudflare-dispatch
npm install
npx wrangler login                       # 이미 로그인했다면 생략
npx wrangler secret put GITHUB_DISPATCH_TOKEN   # 위에서 만든 PAT 붙여넣기
npx wrangler deploy
```

배포하면 `https://alerts-evt-dispatch.<계정>.workers.dev`가 생기고, cron(`12 22 * * SUN-FRI`)이 자동 등록됩니다.

## 3. 확인

```powershell
# 설정 상태(KST 시각·repo·workflow·토큰 유무)
curl https://alerts-evt-dispatch.<계정>.workers.dev/health

# 즉시 한 번 디스패치 (DISPATCH_SECRET을 등록했다면 -H "X-Dispatch-Secret: ..." 추가)
curl -X POST "https://alerts-evt-dispatch.<계정>.workers.dev/dispatch?mode=auto"
```

- `/dispatch` 가 `{"ok": true, "status": 204, ...}` 를 돌려주면 성공입니다. GitHub 저장소의 **Actions** 탭에
  `Daily Finance Report` 실행이 `workflow_dispatch`로 하나 생깁니다.
- 정시 실행은 워커 로그에서 `dispatch_ok` 로 남습니다. 실패하면 `dispatch_failed`와 함께
  상태 코드·사유(401 토큰 무효 / 403 권한 부족 / 404 저장소·파일명 / 422 inputs)가 찍힙니다.
- 5xx·네트워크 오류는 5초·10초 뒤 두 번 더 시도합니다(최대 3회).

## 4. 기존 GitHub schedule 끄기 (전환 체크리스트)

> **중요**: 워크플로 변경(`.github/workflows/daily_report.yml`)은 `docs/workflow-patches/daily-report-dispatch-dedupe.patch`
> 로 들어 있습니다. 아래 1번으로 먼저 적용해야 중복 가드와 `GITHUB_SCHEDULE_ENABLED` 스위치가 생깁니다.

1. 저장소 루트에서 패치 적용 후 커밋·push
   ```bash
   git apply docs/workflow-patches/daily-report-dispatch-dedupe.patch
   git commit -am "ci: 07:12 정시 디스패치 전환용 중복 가드·schedule 스위치"
   git push
   ```
   → `concurrency`(동시 실행 차단), `force` 입력, **같은 날 중복 발송 가드**(`scripts/check_duplicate_report.py`),
   `schedule` 실행 스위치가 켜집니다.
2. 위 2~3단계로 워커를 배포하고 `/dispatch` 로 한 번 성공시키기
3. `Settings → Secrets and variables → Actions → Variables` 에 **`GITHUB_SCHEDULE_ENABLED` = `false`** 추가
   → GitHub `schedule` 실행이 꺼지고 워커 cron만 남습니다. (되돌리려면 변수를 지우거나 `true`)
4. 다음 날 07:12 KST에 실행 시각을 확인

### 전환 기간(1~3단계 사이)에 중복이 나지 않는 이유

- 워커가 07:12에 띄운 실행이 리포트를 보내면 `main.py`가 Worker KV(`/sync-report`)에 `synced_at`을 남깁니다.
- 11시쯤 밀려서 도착한 `schedule` 실행은 첫 단계 `check_duplicate_report.py`에서 **오늘(KST) 발송분이 있음**을
  확인하고 곧바로 건너뜁니다. `concurrency`가 동시 실행도 막습니다.
- 반대로 워커 디스패치가 실패했거나 발송 전에 죽었다면 KV에 오늘 기록이 없으므로 `schedule` 실행이 정상 발송합니다
  (fail-open — 발송 누락이 중복보다 나쁘기 때문).

## 5. 설정 값

| 이름 | 종류 | 기본값 | 설명 |
|---|---|---|---|
| `GITHUB_DISPATCH_TOKEN` | secret | – | 필수. fine-grained PAT (Actions: Read and write) |
| `GITHUB_REPO` | vars | `nomark0417-del/Alerts_evt` | 디스패치 대상 저장소 |
| `GITHUB_WORKFLOW_FILE` | vars | `daily_report.yml` | 워크플로 파일명 |
| `GITHUB_REF` | vars | `main` | 실행 브랜치 |
| `DISPATCH_MODE` | vars | `auto` | `auto`/`daily`/`weekly` (`auto`는 KST 월·일을 weekly로 매핑) |
| `DISPATCH_SECRET` | secret | – | 선택. 설정 시 `POST /dispatch`에 `X-Dispatch-Secret` 헤더 필요 |

## 6. 로컬 개발

```powershell
cp .dev.vars.example .dev.vars   # 토큰 채우기
npm run dev                      # http://127.0.0.1:8787/health
npm run typecheck
npm run test                     # vitest: 디스패치 URL·본문·재시도·일요일 스킵·/health 검증
```

`wrangler dev --test-scheduled` 로 cron 실행을 흉내 낼 수 있습니다:
`curl "http://127.0.0.1:8787/__scheduled?cron=12+22+*+*+SUN-FRI"`
