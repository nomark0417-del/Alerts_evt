# Alerts_evt

개인투자자와 거시경제 관점의 **데일리 모닝 브리핑 & 주간 매크로 리포트** 텔레그램 자동화 봇입니다.

## 발송 스케줄 (GitHub Actions)
- **화~토 오전 7시경 (KST)** (`50 21 * * 1-5` UTC, KST 06:50 트리거): 데일리 모닝 브리핑 (`daily`)
- **월요일 오전 7시경 (KST)** (`50 21 * * 0` UTC, KST 06:50 트리거): 주간 매크로 리뷰 & 이번 주 전략 (`weekly`)
- 일요일 아침 중복 발송은 제외되었습니다. (`workflow_dispatch`로 수동 실행 시 `auto` / `daily` / `weekly` 선택 가능)

## 수집 지표 및 뉴스 소스
- **증시 & 심리**: S&P 500(`^GSPC`), 나스닥(`^IXIC`), 필라델피아 반도체(`^SOX`), 코스피(`^KS11`), VIX(`^VIX`)
- **금리**: 미 국채 10년물·2년물(미 재무부 공식 수익률곡선, 장애 시 Yahoo `^TNX`/3개월물 `^IRX` 폴백) 및 10Y-2Y 장단기 금리차 자동 계산
- **외환**: 달러 인덱스(`DX-Y.NYB`), 원/달러 환율(`KRW=X`)
- **원자재 & 위험자산**: WTI 유가(`CL=F`), 금 선물(`GC=F`), 비트코인(`BTC-USD`)
- **뉴스 RSS**: CNBC Economy / Finance, Google News 글로벌 매크로, 연합뉴스 마켓 / 경제, 한국경제 금융, Google News 국내 경제 (최신 기사 필터 및 중복 제거) + 선택적 네이버 뉴스 API

## 필요한 GitHub Secrets / Variables
- `TELEGRAM_TOKEN`: 텔레그램 봇 토큰
- `TELEGRAM_CHAT_ID`: 수신 채팅 ID
- `GEMINI_API_KEY`: Google AI Studio Gemini API 키
- `REPORT_SYNC_SECRET`: Cloudflare Worker `/sync-report` 인증용 비밀 키
- `WORKER_SYNC_URL` *(Variable)*: Cloudflare Worker 동기화 URL (`https://<worker-url>/sync-report`)
- *(선택)* `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`: 아침 리포트를 Gmail로도 동시에 받을 때 사용 (`EMAIL_TO` Variable로 수신 주소 변경 가능)
- *(선택)* `NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET`: 네이버 뉴스 검색 API 키
- *(선택 Variable)* `GEMINI_MODEL`: 우선 사용할 Gemini 모델 지정

## Gmail 동시 발송 설정 (선택)
Google 2단계 인증 후 [Google 앱 비밀번호](https://myaccount.google.com/apppasswords)에서 16자리 앱 비밀번호를 발급받아 아래 스크립트로 1회 등록하면, 매일 아침 텔레그램과 동일한 리포트를 Gmail HTML 뉴스레터로도 받아볼 수 있습니다.
```powershell
.\setup-email-secret.ps1
```

## 양방향 텔레그램 챗봇 (`worker/`, Cloudflare Workers + KV)
아침 정기 리포트 발송 후 `main.py`가 Cloudflare Worker(`/sync-report`)로 리포트 전문과 지표를 동기화해 KV에 저장하며, 사용자는 같은 텔레그램 채팅방에서 즉시 질문하고 답변을 받을 수 있습니다.

- **지원 명령어**: `/도움말`, `/리포트`(최신 아침 리포트 다시 보기), `/지표`(실시간 증시·금리·환율 조회), `/초기화`(대화 문맥 초기화), 자유 질문(최대 6턴 문맥 + 최신 아침 리포트 기억)
- **초기 시크릿/Webhook 등록 (1회 실행)**:
```powershell
.\worker\setup-secrets.ps1
```

## 로컬 테스트 명령어
```bash
# 오프라인 로직 검증 (지표 포맷, HTML 정제, 분할 전송 로직)
python main.py --dry-run --mode daily
python main.py --dry-run --mode weekly

# 실제 지표 & RSS 뉴스 수집 결과만 확인 (Gemini/Telegram 미호출)
python main.py --fetch-only --mode daily
```
