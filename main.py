"""
텔레그램 기반 AI 금융 매크로 분석 및 사고력 훈련 봇 (main.py)
기반 아키텍처: https://m.blog.naver.com/jaemin7362/224315588618 (260614 텔레그램 기반 금융 ai봇 구축기)

특징:
- Gemini API 버전 호환성(v1, v1beta) 자동 순회 및 404 에러 원천 차단
- 사용 가능한 모델 자동 감지(models list 엔드포인트) + 다중 백업 모델 지원
- 야후 RSS 404 URL 보정 및 대체 피드 자동 폴백
- 텔레그램 4,000자 초과 시 줄 단위 분할 및 Markdown 에러 시 일반 텍스트 재전송
"""

import argparse
import html
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import requests

try:
    import yfinance as yf
except ImportError:
    yf = None


def _clean_env(key: str, default: str = "") -> str:
    """환경변수 양끝의 공백, 줄바꿈, 따옴표를 안전하게 제거합니다."""
    val = os.getenv(key, default) or ""
    return val.strip().strip("'\"")


# =====================================================================
# 1. 환경변수 및 상수 설정
# =====================================================================
TELEGRAM_TOKEN = _clean_env("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = _clean_env("TELEGRAM_CHAT_ID")
GEMINI_API_KEY = _clean_env("GEMINI_API_KEY")
NAVER_CLIENT_ID = _clean_env("NAVER_CLIENT_ID")
NAVER_CLIENT_SECRET = _clean_env("NAVER_CLIENT_SECRET")
GEMINI_MODEL = _clean_env("GEMINI_MODEL")

# 404 Not Found 방지를 위한 Gemini 모델 및 엔드포인트 우선순위 후보군
DEFAULT_GEMINI_MODELS: List[str] = [
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
    "gemini-flash-latest",
    "gemini-pro-latest",
    "gemini-2.0-flash-exp",
    "gemini-1.5-flash",
    "gemini-1.5-pro",
]

# 수집 대상 매크로 지표 티커 정의
MARKET_TICKERS: Dict[str, str] = {
    "🇺🇸 S&P 500": "^GSPC",
    "🇰🇷 코스피": "^KS11",
    "📊 VIX (공포지수)": "^VIX",
    "🇺🇸 10년물 국채 금리 (%)": "^TNX",
    "🇰🇷 원/달러 환율": "KRW=X",
    "🛢️ WTI 국제유가": "CL=F",
    "🥇 금 선물": "GC=F",
}

# 금리 지표는 % 변화율이 아닌 bp(basis point, 1%p = 100bp) 단위로 표시
RATE_TICKERS = {"^TNX"}

# 네이버 뉴스 검색어 (자본시장/거시경제 핵심 키워드)
NAVER_NEWS_QUERY = "거시경제 OR 파생상품 OR 국제유가 OR 한국은행"

# 보조 글로벌/국내 경제 RSS 피드 (야후 RSS 404 방지 URL 최신화)
RSS_FEEDS: List[Tuple[str, str]] = [
    ("Yahoo Finance Global", "https://finance.yahoo.com/news/rss"),
    (
        "Google News Korea (경제/금융)",
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote("거시경제 OR 한국은행 OR 국채금리 OR 환율")
        + "&hl=ko&gl=KR&ceid=KR:ko",
    ),
]

TELEGRAM_MAX_LENGTH = 4000


# =====================================================================
# 2. 데이터 수집 레이어 (Data Pipeline)
# =====================================================================
def format_market_metric(name: str, ticker: str, current: float, previous: float) -> str:
    """개별 지표의 현재가와 전일 대비 변동폭(금리는 bp, 일반 지표는 변화율 %)을 포맷팅합니다."""
    if previous == 0:
        return f"- {name}: {current:,.2f} (변동 데이터 없음)"

    change = current - previous
    sign = "+" if change > 0 else ""

    if ticker in RATE_TICKERS:
        bp = change * 100  # 0.05%p = 5.0bp
        return f"- {name}: {current:,.2f}% ({sign}{bp:,.1f}bp)"

    pct = (change / previous) * 100
    return f"- {name}: {current:,.2f} ({sign}{change:,.2f} / {sign}{pct:,.2f}%)"


def get_market_data() -> str:
    """yfinance를 통해 주요 매크로 지표를 수집하고 bp 및 등락률을 계산합니다."""
    if yf is None:
        return "⚠️ yfinance 라이브러리가 설치되어 있지 않습니다. (pip install yfinance)"

    market_info: List[str] = []
    for name, ticker in MARKET_TICKERS.items():
        try:
            hist = yf.Ticker(ticker).history(period="5d")
            closes = hist["Close"].dropna()
            if len(closes) >= 2:
                current = float(closes.iloc[-1])
                previous = float(closes.iloc[-2])
                market_info.append(format_market_metric(name, ticker, current, previous))
            elif len(closes) == 1:
                current = float(closes.iloc[-1])
                market_info.append(f"- {name}: {current:,.2f} (전일 비교 데이터 부족)")
            else:
                market_info.append(f"- {name}: 데이터 수신 없음")
        except Exception as exc:
            market_info.append(f"- {name}: 수집 오류 ({exc})")

    return "\n".join(market_info)


def clean_html_text(raw_text: str) -> str:
    """네이버 뉴스 API 응답에 포함된 HTML 태그(<b> 등)와 엔티티(&quot; 등)를 제거합니다."""
    no_tags = re.sub(r"<[^>]+>", "", raw_text or "")
    unescaped = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def get_naver_news(display: int = 4) -> List[str]:
    """네이버 뉴스 검색 API를 호출하여 자본시장 및 거시경제 핵심 기사를 추출합니다."""
    if not NAVER_CLIENT_ID or not NAVER_CLIENT_SECRET:
        return []

    url = "https://openapi.naver.com/v1/search/news.json"
    headers = {
        "X-Naver-Client-Id": NAVER_CLIENT_ID,
        "X-Naver-Client-Secret": NAVER_CLIENT_SECRET,
    }
    params = {
        "query": NAVER_NEWS_QUERY,
        "display": display,
        "sort": "sim",
    }

    try:
        response = requests.get(url, headers=headers, params=params, timeout=10)
        response.raise_for_status()
        items = response.json().get("items", [])
        news_list: List[str] = []
        for idx, item in enumerate(items, start=1):
            title = clean_html_text(item.get("title", ""))
            desc = clean_html_text(item.get("description", ""))
            link = item.get("originallink") or item.get("link") or ""
            news_list.append(f"[네이버 뉴스 {idx}] {title}\n  - 요약: {desc}\n  - 링크: {link}")
        return news_list
    except Exception as exc:
        print(f"⚠️ 네이버 뉴스 API 수집 안내: {exc}")
        return []


def get_rss_news(max_items_per_feed: int = 3) -> List[str]:
    """Yahoo Global RSS 및 Google Korea RSS에서 주요 경제 헤드라인을 수집합니다."""
    collected: List[str] = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    for source_name, feed_url in RSS_FEEDS:
        try:
            resp = requests.get(feed_url, headers=headers, timeout=10)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            items = root.findall(".//item")[:max_items_per_feed]
            for item in items:
                title = clean_html_text(item.findtext("title", default=""))
                link = (item.findtext("link", default="") or "").strip()
                if title:
                    collected.append(f"[{source_name}] {title} ({link})")
        except Exception as exc:
            print(f"ℹ️ RSS 수집 참고 ({source_name}): {exc}")

    return collected


def collect_all_news() -> str:
    """네이버 뉴스 API와 글로벌/국내 RSS 뉴스를 결합하여 문자열로 반환합니다."""
    naver_items = get_naver_news(display=4)
    rss_items = get_rss_news(max_items_per_feed=3)
    combined = naver_items + rss_items
    if not combined:
        return "수집된 뉴스 데이터가 없습니다. (지표 중심으로 분석을 진행합니다)"
    return "\n\n".join(combined)


# =====================================================================
# 3. AI 분석 및 프롬프트 레이어 (Prompt Engineering & Multi-Version Gemini API)
# =====================================================================
def build_economist_prompt(date_str: str, market_summary: str, news_summary: str) -> str:
    """블로그에 설계된 수석 이코노미스트 & 금융권 멘토 페르소나 프롬프트를 생성합니다."""
    return f"""당신은 글로벌 매크로를 입체적으로 해석하는 수석 이코노미스트이자, 금융공기업·은행권 취업을 준비하는 대학생의 사고력을 훈련시키는 멘토입니다.

[작성 기준일]
{date_str}

[수집된 마켓 지표]
{market_summary}

[수집된 핵심 뉴스]
{news_summary}

[작성 원칙]
- 시선의 우선순위: 【1순위】 금융공기업·정책당국·은행권 실무자의 관점 (통화정책, 금융시스템 안정성, 자본시장 인프라, 건전성 및 유동성 관리, 기업여신/리스크 관리)
- 결론만 던지지 말고 '왜 그렇게 연결되는가(인과의 사슬)'를 한 단계씩 풀어, 학생이 사고 과정을 따라오며 체화하게 하세요.
- 핵심 지표를 언급할 때는 그 수치가 역사적·정상 범위 대비 어느 수준인지 한 마디로 짚어 학생이 '감'을 잡게 하세요.
- 텔레그램 메시지에서 가독성이 높도록 깔끔한 구조로 작성하세요.

아래 4단계 순서로 리포트를 작성하세요.

1. 📊 오늘의 시황 & 사고의 흐름 (Macro & Reasoning)
   - 수집된 주가지수, 국채 금리(bp 변동), 환율, 유가, 금, VIX 지표 간의 상관관계를 인과관계 사슬로 연결해 해설하세요.
   - 시장의 기본 해석뿐만 아니라, 반대로 움직일 수 있는 대안 시나리오(반대 시나리오)도 함께 제시하세요.

2. 🧠 금융권 사고력 훈련 Q&A (Strategic Q&A)
   - 단순 암기형이 아니라 상충하는 가치와 딜레마 상황에서 결단을 내리는 질문 2개를 출제하세요.
   - [Q1. 정책·직무 통찰]: 한국은행, 금융감독원, 예금보험공사, 산업은행 등 금융공기업·정책당국 관점의 질문
   - [Q2. 전략적 딜레마]: 시중은행·자본시장 실무자 입장에서 수익성 vs 건전성, 유동성 공급 vs 리스크 관리 등이 충돌하는 딜레마 질문
   - 각 질문 바로 아래에는 사용자가 직접 답을 적어볼 수 있도록 반드시 "✍️ 내 답변:" 이라는 빈 줄을 남기세요.

3. 🧭 생각 넓히기 (Expand Your Thinking)
   - 오늘의 이슈를 중장기 구조적 변화나 타 산업/글로벌 정책과 연결해 사고를 확장할 수 있는 열린 질문 1개를 제시하세요.

4. 📋 모범답안 (Strategic Q&A 해설)
   - 리포트 맨 하단에 [Q1], [Q2]에 대한 논리적 접근 프레임워크와 실무자 수준의 모범답안 해설을 구체적으로 배치하세요.
"""


def discover_available_gemini_models(api_key: str) -> List[Tuple[str, str]]:
    """
    현재 API 키로 호출 가능한 Gemini 엔드포인트(api_version, model_name) 쌍을 자동 탐색합니다.
    """
    excluded_keywords = (
        "embedding",
        "vision",
        "tts",
        "image",
        "audio",
        "robotics",
        "computer-use",
        "deep-research",
    )
    discovered: List[Tuple[str, str]] = []
    for ver in ["v1beta", "v1"]:
        list_url = f"https://generativelanguage.googleapis.com/{ver}/models?key={api_key}"
        try:
            resp = requests.get(list_url, timeout=12)
            if resp.status_code == 200:
                data = resp.json().get("models", [])
                for item in data:
                    name = item.get("name", "")
                    methods = item.get("supportedGenerationMethods", [])
                    if "generateContent" in methods and "gemini" in name:
                        short_name = name.replace("models/", "", 1)
                        if not any(kw in short_name for kw in excluded_keywords):
                            discovered.append((ver, short_name))
        except Exception as exc:
            print(f"ℹ️ Gemini 모델 목록 조회 참고 ({ver}): {exc}")
    return discovered


def generate_ai_report(prompt: str) -> str:
    """
    Google Gemini REST API를 호출하여 매크로 리포트 및 Q&A를 생성합니다.
    v1beta 및 v1의 다중 모델을 순차 시도하여 404 Not Found를 완벽히 방지합니다.
    """
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")

    # 1. 시도할 (API버전, 모델명) 목록 구성
    attempts: List[Tuple[str, str]] = []

    # 사용자가 직접 환경변수로 지정한 경우 우선 배치
    if GEMINI_MODEL:
        attempts.append(("v1beta", GEMINI_MODEL))
        attempts.append(("v1", GEMINI_MODEL))

    # 안정적인 기본 모델군 우선 시도
    for model in DEFAULT_GEMINI_MODELS:
        for ver in ["v1beta", "v1"]:
            pair = (ver, model)
            if pair not in attempts:
                attempts.append(pair)

    # API 키 기반 자동 발견 모델 추가 (폴백용)
    discovered = discover_available_gemini_models(GEMINI_API_KEY)
    for pair in discovered:
        if pair not in attempts:
            attempts.append(pair)

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.4,
            "topP": 0.9,
        },
    }

    last_error: Optional[Exception] = None
    for api_ver, model_name in attempts:
        url = (
            f"https://generativelanguage.googleapis.com/{api_ver}/models/"
            f"{model_name}:generateContent?key={GEMINI_API_KEY}"
        )
        try:
            response = requests.post(url, json=payload, timeout=90)
            if response.status_code == 404:
                continue
            response.raise_for_status()
            data = response.json()

            candidates = data.get("candidates", [])
            if not candidates:
                continue

            parts = candidates[0].get("content", {}).get("parts", [])
            text = "".join(part.get("text", "") for part in parts).strip()
            if text:
                print(f"✅ Gemini [{api_ver}] '{model_name}' 모델로 AI 리포트 생성 완료!")
                return text
        except Exception as exc:
            last_error = exc
            print(f"ℹ️ Gemini [{api_ver}] '{model_name}' 시도 실패: {exc}")

    raise RuntimeError(
        f"사용 가능한 Gemini 모델을 찾지 못했습니다. (마지막 오류: {last_error})\n"
        f"API 키가 올바른지 Google AI Studio에서 확인해 주세요."
    )


# =====================================================================
# 4. 전송 및 클라이언트 레이어 (Telegram Delivery)
# =====================================================================
def split_message(text: str, max_length: int = TELEGRAM_MAX_LENGTH) -> List[str]:
    """
    텔레그램 4,000자 제한을 준수하기 위해 줄(line) 단위로 안전하게 분할합니다.
    """
    if not text:
        return []

    chunks: List[str] = []
    current_lines: List[str] = []
    current_len = 0

    for line in text.split("\n"):
        while len(line) > max_length:
            if current_lines:
                chunks.append("\n".join(current_lines))
                current_lines = []
                current_len = 0
            chunks.append(line[:max_length])
            line = line[max_length:]

        additional_len = len(line) + (1 if current_lines else 0)
        if current_len + additional_len > max_length:
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_len = len(line)
        else:
            current_lines.append(line)
            current_len += additional_len

    if current_lines:
        chunks.append("\n".join(current_lines))

    return chunks


def send_telegram_message(
    text: str,
    token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> bool:
    """
    텔레그램 봇 API로 메시지를 분할 전송합니다.
    Markdown 파싱 오류 발생 시 parse_mode를 제거하고 일반 텍스트로 자동 재전송합니다.
    """
    bot_token = (token if token is not None else TELEGRAM_TOKEN).strip()
    if bot_token.lower().startswith("bot") and ":" in bot_token:
        bot_token = bot_token[3:]
    target_chat_id = (chat_id if chat_id is not None else TELEGRAM_CHAT_ID).strip()

    if not bot_token or not target_chat_id:
        raise ValueError("TELEGRAM_TOKEN 또는 TELEGRAM_CHAT_ID 환경변수가 설정되지 않았습니다.")

    parts = split_message(text, max_length=TELEGRAM_MAX_LENGTH)
    if not parts:
        print("⚠️ 전송할 메시지 본문이 비어 있습니다.")
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    all_success = True

    for idx, part in enumerate(parts, start=1):
        payload = {
            "chat_id": target_chat_id,
            "text": part,
            "parse_mode": "Markdown",
        }
        try:
            response = requests.post(url, json=payload, timeout=15)
            if response.status_code == 429:
                retry_after = response.json().get("parameters", {}).get("retry_after", 3)
                print(f"⏳ 텔레그램 요청 제한(429). {retry_after}초 후 재시도합니다.")
                time.sleep(float(retry_after))
                response = requests.post(url, json=payload, timeout=15)

            if response.status_code != 200:
                print(
                    f"ℹ️ 구간 {idx}/{len(parts)} Markdown 전송 실패 "
                    f"(HTTP {response.status_code}): {response.text}"
                )
                del payload["parse_mode"]
                fallback_resp = requests.post(url, json=payload, timeout=15)
                if fallback_resp.status_code != 200:
                    print(
                        f"⚠️ 구간 {idx}/{len(parts)} 폴백 전송 실패 "
                        f"(HTTP {fallback_resp.status_code}): {fallback_resp.text}"
                    )
                    all_success = False
        except Exception as exc:
            print(f"⚠️ 텔레그램 전송 오류 (구간 {idx}/{len(parts)}): {exc}")
            all_success = False

        if idx < len(parts):
            time.sleep(1)

    return all_success


# =====================================================================
# 5. 메인 파이프라인 실행 및 Dry-Run 검증 모드
# =====================================================================
def get_kst_date_str() -> str:
    """한국 표준시(KST, UTC+9) 기준 오늘 날짜 문자열을 반환합니다."""
    kst = timezone(timedelta(hours=9))
    now_kst = datetime.now(kst)
    weekdays = ["월", "화", "수", "목", "금", "토", "일"]
    return now_kst.strftime(f"%Y년 %m월 %d일 ({weekdays[now_kst.weekday()]})")


def run_pipeline(dry_run: bool = False) -> str:
    """전체 수집 -> 프롬프트 구성 -> AI 리포트 생성 -> 텔레그램 발송 파이프라인을 실행합니다."""
    date_str = get_kst_date_str()
    print(f"🚀 [{date_str}] 텔레그램 AI 금융봇 파이프라인 시작")

    if not dry_run:
        missing_vars = [
            name
            for name, val in [
                ("GEMINI_API_KEY", GEMINI_API_KEY),
                ("TELEGRAM_TOKEN", TELEGRAM_TOKEN),
                ("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID),
            ]
            if not val
        ]
        if missing_vars:
            raise ValueError(
                f"필수 환경변수가 설정되지 않았습니다: {', '.join(missing_vars)}"
            )

    if dry_run:
        print("🧪 [Dry-Run 모드] 샘플 데이터로 로직을 검증합니다.")
        market_summary = "\n".join(
            [
                format_market_metric("🇺🇸 S&P 500", "^GSPC", 5842.47, 5810.12),
                format_market_metric("🇰🇷 코스피", "^KS11", 2615.30, 2630.80),
                format_market_metric("📊 VIX (공포지수)", "^VIX", 18.45, 16.90),
                format_market_metric("🇺🇸 10년물 국채 금리 (%)", "^TNX", 4.38, 4.31),
                format_market_metric("🇰🇷 원/달러 환율", "KRW=X", 1388.50, 1379.00),
                format_market_metric("🛢️ WTI 국제유가", "CL=F", 74.80, 72.50),
                format_market_metric("🥇 금 선물", "GC=F", 2735.20, 2718.00),
            ]
        )
        news_summary = (
            "[네이버 뉴스 1] 미 국채 10년물 금리 상승 속 원/달러 환율 1,380원대 후반 등락\n"
            "  - 요약: 강달러 압력 확대와 금융안정 지표 점검 필요성 부각\n"
            "  - 링크: https://news.naver.com/"
        )
    else:
        print("1️⃣ 글로벌 및 국내 매크로 마켓 데이터 수집 중...")
        market_summary = get_market_data()
        print("2️⃣ 네이버 뉴스 API 및 RSS 핵심 뉴스 수집 중...")
        news_summary = collect_all_news()

    prompt = build_economist_prompt(date_str, market_summary, news_summary)

    if dry_run and not GEMINI_API_KEY:
        report = (
            f"📅 *{date_str} 모닝 매크로 & 금융권 사고력 훈련 리포트*\n\n"
            f"*[수집된 매크로 지표 요약]*\n{market_summary}\n\n"
            "1. 📊 *오늘의 시황 & 사고의 흐름*\n"
            "- 미 10년물 국채 금리가 +7.0bp 상승(4.38%)하며 환율 상승 압력으로 작용했습니다.\n\n"
            "2. 🧠 *금융권 사고력 훈련 Q&A*\n"
            "*[Q1. 정책·직무 통찰]*\n"
            "환율 상승과 국내 내수 둔화 국면에서 한국은행이 최우선 고려할 금융안정 변수는?\n"
            "✍️ 내 답변:\n\n"
            "*[Q2. 전략적 딜레마]*\n"
            "한계기업 유동성 지원과 BIS 비율 건전성 관리의 우선순위는?\n"
            "✍️ 내 답변:\n\n"
            "3. 🧭 *생각 넓히기*\n"
            "- 고유가·강달러 복합 국면에서의 환헤지 전략.\n\n"
            "4. 📋 *모범답안 (Strategic Q&A 해설)*\n"
            "- [Q1/Q2 해설 내용]"
        )
    else:
        print("3️⃣ Google Gemini AI 분석 리포트 생성 중...")
        header = f"📅 *{date_str} 모닝 매크로 & 금융권 사고력 훈련 리포트*\n\n*[수집된 매크로 지표 요약]*\n{market_summary}\n\n"
        ai_body = generate_ai_report(prompt)
        report = header + ai_body

    if dry_run:
        chunks = split_message(report)
        print(f"✅ [Dry-Run 완료] 생성 길이: {len(report)}자 (분할: {len(chunks)}개)")
        return report

    print("4️⃣ 텔레그램 메시지 전송 중...")
    if not send_telegram_message(report):
        raise RuntimeError(
            "텔레그램 메시지 전송에 실패했습니다. "
            "TELEGRAM_TOKEN, TELEGRAM_CHAT_ID 및 봇과의 대화 시작(/start) 여부를 확인해 주세요."
        )
    print("✅ 텔레그램 AI 금융봇 리포트 발송 완료!")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="텔레그램 기반 AI 금융 매크로 분석 봇")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="외부 API 호출 없이 로컬에서 지표 포맷팅·프롬프트 생성·메시지 분할 로직을 검증합니다.",
    )
    args = parser.parse_args()
    output = run_pipeline(dry_run=args.dry_run)
    if args.dry_run:
        print("\n" + "=" * 60)
        print(output)
        print("=" * 60)
