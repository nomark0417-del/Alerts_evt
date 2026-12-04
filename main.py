"""
텔레그램 기반 개인투자 · 글로벌 매크로 데일리/주간 리포트 봇 (main.py)

특징:
- 글로벌/국내 핵심 매크로 지표 12종(1D 변동 + 5D 추세 + 기준일 + 10Y-2Y 금리차) 수집
- CNBC · 한국경제 · Google News 최신 RSS(24~36시간 필터 + 중복 제거) 및 선택적 네이버 뉴스 연동
- 개인투자자 관점(화~토 데일리 모닝 브리핑 / 월요일 주간 리뷰·전략) 프롬프트 분기
- Gemini 가용 모델 자동 탐색·우선순위 정렬(Flash 우선, Lite 최후) 및 일시적 오류 재시도
- 텔레그램 HTML 전용 포맷(스포일러 <tg-spoiler> 지원), 태그 안전 분할, 전송 재시도
"""

import argparse
import csv
import email.utils
import html
import io
import os
import re
import smtplib
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, List, Optional, Set, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # type: ignore[assignment]

import requests

try:
    import yfinance as yf
except ImportError:
    yf = None


def _configure_console_utf8() -> None:
    """Windows 콘솔 환경에서 이모지 및 한글 출력 인코딩 오류를 방지합니다."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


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
WORKER_SYNC_URL = _clean_env("WORKER_SYNC_URL")
REPORT_SYNC_SECRET = _clean_env("REPORT_SYNC_SECRET")
GMAIL_ADDRESS = _clean_env("GMAIL_ADDRESS")
GMAIL_APP_PASSWORD = _clean_env("GMAIL_APP_PASSWORD").replace(" ", "")
EMAIL_TO = _clean_env("EMAIL_TO")

KST = timezone(timedelta(hours=9))
US_EASTERN = ZoneInfo("America/New_York") if ZoneInfo is not None else timezone(timedelta(hours=-5))

# 탐색 실패 시 사용할 예비 Gemini 모델 목록
DEFAULT_GEMINI_MODELS: List[str] = [
    "gemini-flash-latest",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
    "gemini-pro-latest",
    "gemini-flash-lite-latest",
]

EXCLUDED_MODEL_KEYWORDS = (
    "embedding",
    "vision",
    "tts",
    "image",
    "audio",
    "robotics",
    "computer-use",
    "deep-research",
    "gemma",
    "learnlm",
    "aqa",
    "bison",
)

# 수집 대상 매크로 지표 그룹 ([금리]는 미 재무부 공식 수익률곡선 우선 수집, 장애 시 Yahoo ^TNX/^IRX 폴백)
MARKET_GROUPS: List[Tuple[str, List[Tuple[str, str]]]] = [
    (
        "[증시 & 심리]",
        [
            ("🇺🇸 S&P 500", "^GSPC"),
            ("💻 나스닥", "^IXIC"),
            ("🔌 필라델피아 반도체", "^SOX"),
            ("🇰🇷 코스피", "^KS11"),
            ("📊 VIX (공포지수)", "^VIX"),
        ],
    ),
    ("[금리]", []),
    (
        "[외환]",
        [
            ("💵 달러 인덱스 (DXY)", "DX-Y.NYB"),
            ("🇰🇷 원/달러 환율", "KRW=X"),
        ],
    ),
    (
        "[원자재 & 위험자산]",
        [
            ("🛢️ WTI 국제유가", "CL=F"),
            ("🥇 금 선물", "GC=F"),
            ("₿ 비트코인 (BTC)", "BTC-USD"),
        ],
    ),
]

RATE_TICKERS = {"^TNX", "^IRX", "US10Y", "US2Y"}
CONTINUOUS_TICKERS = {"DX-Y.NYB", "KRW=X", "CL=F", "GC=F", "BTC-USD"}
US_EQUITY_TICKERS = {"^GSPC", "^IXIC", "^SOX", "^VIX"}

# 네이버 뉴스 검색어 (네이버 검색 API는 OR 대신 공백 포함 '|' 연산자 사용)
NAVER_NEWS_QUERY = "미국증시 | 코스피 | 환율 | 기준금리 | 국채금리"

# 검증된 글로벌/국내 RSS 피드: (출처명, URL, 최대 수집 건수, Google News 여부)
RSS_FEEDS: List[Tuple[str, str, int, bool]] = [
    (
        "CNBC Economy",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
        3,
        False,
    ),
    (
        "CNBC Finance",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664",
        2,
        False,
    ),
    (
        "Google News 글로벌 매크로",
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote("Federal Reserve OR Treasury yield OR S&P 500 OR inflation when:1d")
        + "&hl=en-US&gl=US&ceid=US:en",
        3,
        True,
    ),
    (
        "연합뉴스 마켓",
        "https://www.yna.co.kr/rss/market.xml",
        3,
        False,
    ),
    (
        "연합뉴스 경제",
        "https://www.yna.co.kr/rss/economy.xml",
        2,
        False,
    ),
    (
        "한국경제 금융",
        "https://www.hankyung.com/feed/finance",
        2,
        False,
    ),
    (
        "Google News 국내 경제",
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote("기준금리 OR 환율 OR 코스피 OR 미국증시 OR 국채금리 when:1d")
        + "&hl=ko&gl=KR&ceid=KR:ko",
        2,
        True,
    ),
]

TELEGRAM_MAX_LENGTH = 3800
MAX_TOTAL_NEWS_ITEMS = 14
TELEGRAM_ALLOWED_TAGS = ("b", "i", "code", "tg-spoiler")


# =====================================================================
# 2. 데이터 수집 레이어 (Market Data & News Pipeline)
# =====================================================================
def format_market_metric(
    name: str,
    ticker: str,
    current: float,
    previous: float,
    prev_5d: Optional[float] = None,
    as_of: Optional[str] = None,
) -> str:
    """개별 지표의 현재가, 전일 대비 변동(금리는 bp, 일반은 %), 5거래일 추세 및 기준일을 포맷팅합니다."""
    date_part = f" [{as_of}]" if as_of else ""
    if previous == 0:
        val_fmt = f"{current:,.0f}" if ticker == "BTC-USD" else f"{current:,.2f}"
        return f"- {name}: {val_fmt} (변동 데이터 없음){date_part}"

    if ticker in RATE_TICKERS:
        bp = (current - previous) * 100
        sign = "+" if bp > 0 else ""
        trend_part = ""
        if prev_5d is not None:
            bp5 = (current - prev_5d) * 100
            sign5 = "+" if bp5 > 0 else ""
            trend_part = f" | 5D {sign5}{bp5:.0f}bp"
        return f"- {name}: {current:.2f}% ({sign}{bp:.1f}bp{trend_part}){date_part}"

    val_str = f"{current:,.0f}" if ticker == "BTC-USD" else f"{current:,.2f}"
    pct = ((current - previous) / previous) * 100
    sign = "+" if pct > 0 else ""
    trend_part = ""
    if prev_5d is not None and prev_5d != 0:
        pct5 = ((current - prev_5d) / prev_5d) * 100
        sign5 = "+" if pct5 > 0 else ""
        trend_part = f" | 5D {sign5}{pct5:,.1f}%"

    return f"- {name}: {val_str} ({sign}{pct:,.2f}%{trend_part}){date_part}"


def format_yield_spread(
    long_curr: float,
    long_prev: float,
    short_curr: float,
    short_prev: float,
    label: str = "10Y-2Y 금리차",
) -> Optional[str]:
    """장기·단기 금리 데이터로 장단기 금리차(스프레드)를 반올림 일관성을 유지해 계산합니다."""
    if not (0 < long_curr < 25 and 0 < short_curr < 25):
        return None

    spread_now = round(round(long_curr, 2) - round(short_curr, 2), 2)
    spread_prev = round(round(long_prev, 2) - round(short_prev, 2), 2)
    delta_bp = round((spread_now - spread_prev) * 100, 1)
    state = "정상" if spread_now >= 0 else "역전"
    return f"- 📐 {label}: {spread_now:+.2f}%p ({delta_bp:+.1f}bp, {state})"


def _fetch_treasury_csv_year(year: int) -> List[Tuple[datetime, float, float]]:
    """미 재무부 공식 일별 국채 수익률곡선 CSV에서 지정 연도의 (날짜, 10년물, 2년물) 행을 파싱합니다."""
    url = (
        f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
        f"daily-treasury-rates.csv/{year}/all"
        f"?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv"
    )
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    resp = requests.get(url, headers=headers, timeout=10)
    resp.raise_for_status()

    rows: List[Tuple[datetime, float, float]] = []
    reader = csv.DictReader(io.StringIO(resp.text))
    for row in reader:
        date_raw = (row.get("Date") or "").strip()
        y10_raw = (row.get("10 Yr") or "").strip()
        y2_raw = (row.get("2 Yr") or "").strip()
        if not date_raw or not y10_raw or not y2_raw:
            continue
        try:
            dt = datetime.strptime(date_raw, "%m/%d/%Y")
            rows.append((dt, float(y10_raw), float(y2_raw)))
        except ValueError:
            continue
    return rows


def get_us_treasury_yields() -> Optional[Dict[str, List[Tuple[date, float]]]]:
    """미 재무부 공식 CSV에서 10년물·2년물 금리 시계열(시간 오름차순)을 조회합니다."""
    current_year = datetime.now(KST).year
    try:
        rows = _fetch_treasury_csv_year(current_year)
        if len(rows) < 6:
            try:
                prev_rows = _fetch_treasury_csv_year(current_year - 1)
                rows.extend(prev_rows)
            except Exception as exc:
                print(f"ℹ️ 미 재무부 전년({current_year - 1}) 데이터 보완 생략: {exc}")

        by_date: Dict[datetime, Tuple[float, float]] = {dt: (y10, y2) for dt, y10, y2 in rows}
        ordered = sorted(by_date.items(), key=lambda item: item[0])
        if len(ordered) < 2:
            return None

        return {
            "US10Y": [(dt.date(), vals[0]) for dt, vals in ordered],
            "US2Y": [(dt.date(), vals[1]) for dt, vals in ordered],
        }
    except Exception as exc:
        print(f"ℹ️ 미 재무부 공식 국채금리 조회 실패 (Yahoo 폴백 사용): {exc}")
        return None


def _expected_us_close_date(now_utc: Optional[datetime] = None) -> date:
    """미국 동부시간(ET) 기준으로 기대되는 가장 최근 미국 정규장 마감일을 반환합니다."""
    ref = now_utc or datetime.now(timezone.utc)
    now_et = ref.astimezone(US_EASTERN)
    weekday = now_et.weekday()
    if weekday < 5:
        if now_et.hour >= 16:
            return now_et.date()
        delta = 3 if weekday == 0 else 1
        return now_et.date() - timedelta(days=delta)
    return now_et.date() - timedelta(days=weekday - 4)


def _format_yfinance_as_of(ticker: str, last_index_dt: datetime, now_utc: datetime) -> str:
    """티커 성격(정규장 지수 vs 24시간 실시간)과 장 마감 여부에 맞춰 기준 시점 라벨을 생성합니다."""
    if ticker in CONTINUOUS_TICKERS:
        return f"KST {now_utc.astimezone(KST).strftime('%m/%d %H:%M')} 실시간"

    bar_date = last_index_dt.date()
    date_label = bar_date.strftime("%m/%d")

    if ticker in US_EQUITY_TICKERS:
        now_et = now_utc.astimezone(US_EASTERN)
        is_us_open = (
            now_et.weekday() < 5
            and ((now_et.hour == 9 and now_et.minute >= 30) or (10 <= now_et.hour < 16))
        )
        if is_us_open and bar_date == now_et.date():
            return f"{date_label} 장중"
        expected_us = _expected_us_close_date(now_utc)
        if bar_date < expected_us:
            return f"{date_label} 종가·직전거래일"
        return f"{date_label} 종가"

    if ticker == "^KS11":
        now_kst = now_utc.astimezone(KST)
        is_kr_open = (
            now_kst.weekday() < 5
            and ((now_kst.hour == 9) or (10 <= now_kst.hour < 15) or (now_kst.hour == 15 and now_kst.minute < 35))
        )
        if is_kr_open and bar_date == now_kst.date():
            return f"{date_label} 장중"
        return f"{date_label} 종가"

    return f"{date_label} 마감"


def _fetch_yfinance_metric(
    name: str,
    ticker: str,
) -> Tuple[str, Optional[Tuple[float, float]]]:
    """단일 Yahoo Finance 티커의 1D/5D 지표를 수집하고 (포맷 라인, (현재가, 전일가))를 반환합니다."""
    try:
        hist = yf.Ticker(ticker).history(period="10d")
        closes = hist["Close"].dropna()
        now_utc = datetime.now(timezone.utc)
        if len(closes) >= 2:
            current = float(closes.iloc[-1])
            previous = float(closes.iloc[-2])
            prev_5d = float(closes.iloc[-6]) if len(closes) >= 6 else None
            as_of = _format_yfinance_as_of(ticker, closes.index[-1], now_utc)
            return (
                format_market_metric(name, ticker, current, previous, prev_5d, as_of),
                (current, previous),
            )
        if len(closes) == 1:
            current = float(closes.iloc[-1])
            as_of = _format_yfinance_as_of(ticker, closes.index[-1], now_utc)
            val_str = f"{current:.2f}%" if ticker in RATE_TICKERS else f"{current:,.2f}"
            return f"- {name}: {val_str} (전일 비교 데이터 부족) [{as_of}]", None
        return f"- {name}: 데이터 수신 없음", None
    except Exception as exc:
        return f"- {name}: 수집 오류 ({exc})", None


def _build_rates_section() -> List[str]:
    """[금리] 섹션을 구성합니다. 미 재무부 공식 10Y/2Y를 우선 사용하고 장애 시 Yahoo ^TNX/^IRX로 폴백합니다."""
    lines = ["[금리]"]
    treasury = get_us_treasury_yields()
    if treasury and len(treasury.get("US10Y", [])) >= 2 and len(treasury.get("US2Y", [])) >= 2:
        expected_us = _expected_us_close_date()
        for label, key in [("🇺🇸 미 국채 10년물", "US10Y"), ("🇺🇸 미 국채 2년물", "US2Y")]:
            series = treasury[key]
            latest_dt, curr = series[-1]
            _, prev = series[-2]
            prev_5d = series[-6][1] if len(series) >= 6 else None
            as_of = (
                f"{latest_dt.strftime('%m/%d')} 마감·미갱신(직전일)"
                if latest_dt < expected_us
                else f"{latest_dt.strftime('%m/%d')} 마감"
            )
            lines.append(format_market_metric(label, key, curr, prev, prev_5d, as_of))

        us10y_curr, us10y_prev = treasury["US10Y"][-1][1], treasury["US10Y"][-2][1]
        us2y_curr, us2y_prev = treasury["US2Y"][-1][1], treasury["US2Y"][-2][1]
        spread_line = format_yield_spread(
            us10y_curr, us10y_prev, us2y_curr, us2y_prev, label="10Y-2Y 금리차"
        )
        if spread_line:
            lines.append(spread_line)
        return lines

    # Yahoo Finance 폴백 (^TNX 10년물 & ^IRX 3개월물)
    rate_pairs: Dict[str, Tuple[float, float]] = {}
    for label, ticker in [("🇺🇸 미 국채 10년물", "^TNX"), ("🇺🇸 미 국채 3개월물", "^IRX")]:
        line, pair = _fetch_yfinance_metric(label, ticker)
        lines.append(line)
        if pair is not None:
            rate_pairs[ticker] = pair

    if "^TNX" in rate_pairs and "^IRX" in rate_pairs:
        spread_line = format_yield_spread(
            rate_pairs["^TNX"][0],
            rate_pairs["^TNX"][1],
            rate_pairs["^IRX"][0],
            rate_pairs["^IRX"][1],
            label="10Y-3M 금리차",
        )
        if spread_line:
            lines.append(spread_line)
    return lines


def get_market_data() -> str:
    """yfinance와 미 재무부 수익률곡선으로 그룹별 매크로 지표를 수집하고 1D/5D/기준일·금리차를 계산합니다."""
    if yf is None:
        return "⚠️ yfinance 라이브러리가 설치되어 있지 않습니다. (pip install yfinance)"

    now_kst_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    sections: List[str] = [
        f"⏱️ 수집 기준: {now_kst_str} (증시·국채=정규장 마감, 외환·선물·BTC=실시간)"
    ]
    for group_title, tickers in MARKET_GROUPS:
        if group_title == "[금리]":
            sections.append("\n".join(_build_rates_section()))
            continue

        lines: List[str] = [group_title]
        for name, ticker in tickers:
            line, _ = _fetch_yfinance_metric(name, ticker)
            lines.append(line)
        sections.append("\n".join(lines))

    return "\n\n".join(sections)


def clean_html_text(raw_text: str) -> str:
    """HTML 태그와 엔티티를 제거하고 연속 공백을 정리합니다."""
    no_tags = re.sub(r"<[^>]+>", " ", raw_text or "")
    unescaped = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped).strip()


def _parse_pub_date(raw_date: str) -> Optional[datetime]:
    """RFC 2822 형식의 pubDate 문자열을 UTC datetime으로 파싱합니다."""
    if not raw_date:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(raw_date.strip())
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _normalize_title_key(title: str) -> str:
    """제목 뒤 언론사 꼬리표와 특수문자를 제거해 중복 판별 키(앞 24자)를 만듭니다."""
    stripped = re.sub(r"\s+-\s+[^-]{2,30}$", "", title or "")
    normalized = re.sub(r"[^0-9a-z가-힣]", "", stripped.lower())
    return normalized[:24]


def _truncate_summary(summary: str, limit: int = 150) -> str:
    """기사 요약을 지정 길이로 깔끔하게 자릅니다."""
    if len(summary) <= limit:
        return summary
    return summary[: limit - 3].rstrip() + "..."


def _format_news_entry(
    source_name: str,
    title: str,
    pub_dt: Optional[datetime],
    summary: str = "",
) -> str:
    """뉴스 1건을 프롬프트 입력용 문자열로 포맷팅합니다."""
    if pub_dt is not None:
        ts_str = pub_dt.astimezone(KST).strftime("%m/%d %H:%M")
        header = f"[{source_name} | {ts_str}] {title}"
    else:
        header = f"[{source_name}] {title}"

    if summary:
        return f"{header}\n  - 요약: {summary}"
    return header


def get_naver_news(
    display: int = 6,
    cutoff: Optional[datetime] = None,
    seen_keys: Optional[Set[str]] = None,
) -> List[str]:
    """네이버 뉴스 검색 API가 설정된 경우 최신순(sort=date) 핵심 기사를 수집합니다."""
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
        "sort": "date",
    }

    try:
        response = requests.get(url, headers=headers, params=params, timeout=10)
        response.raise_for_status()
        items = response.json().get("items", [])

        candidates: List[Tuple[Optional[datetime], str, str, str]] = []
        for item in items:
            title = clean_html_text(item.get("title", ""))
            if not title:
                continue
            pub_dt = _parse_pub_date(item.get("pubDate", ""))
            if cutoff and pub_dt and pub_dt < cutoff:
                continue
            desc = clean_html_text(item.get("description", ""))
            if desc and _normalize_title_key(desc) == _normalize_title_key(title):
                desc = ""
            candidates.append((pub_dt, "네이버 뉴스", title, _truncate_summary(desc) if desc else ""))

        results: List[str] = []
        for pub_dt, src, title, summary in candidates:
            key = _normalize_title_key(title)
            if seen_keys is not None:
                if not key or key in seen_keys:
                    continue
                seen_keys.add(key)
            results.append(_format_news_entry(src, title, pub_dt, summary))
            if len(results) >= 3:
                break
        return results
    except Exception as exc:
        print(f"⚠️ 네이버 뉴스 API 수집 안내: {exc}")
        return []


def get_rss_news(
    cutoff: datetime,
    seen_keys: Optional[Set[str]] = None,
) -> List[List[str]]:
    """각 RSS 피드별로 최신(cutoff 이내) 경제 헤드라인과 요약을 수집합니다."""
    per_feed_lists: List[List[str]] = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    for source_name, feed_url, max_items, is_google_news in RSS_FEEDS:
        feed_entries: List[str] = []
        try:
            resp = requests.get(feed_url, headers=headers, timeout=10)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)

            fresh: List[Tuple[datetime, str, str]] = []
            older: List[Tuple[Optional[datetime], str, str]] = []

            for item in root.findall(".//item")[:20]:
                title = clean_html_text(item.findtext("title", default=""))
                if not title:
                    continue

                pub_dt = _parse_pub_date(item.findtext("pubDate", default=""))
                summary = ""
                if not is_google_news:
                    raw_desc = clean_html_text(item.findtext("description", default=""))
                    raw_desc = re.sub(r"^\([^)]{2,20}\)\s*[^=]{1,25}=\s*", "", raw_desc).strip()
                    if raw_desc and _normalize_title_key(raw_desc) != _normalize_title_key(title):
                        summary = _truncate_summary(raw_desc)

                if pub_dt is not None and pub_dt >= cutoff:
                    fresh.append((pub_dt, title, summary))
                else:
                    older.append((pub_dt, title, summary))

            fresh.sort(key=lambda row: row[0], reverse=True)
            selected: List[Tuple[Optional[datetime], str, str]] = list(fresh[:max_items])
            if not selected:
                older.sort(
                    key=lambda row: row[0] or datetime.min.replace(tzinfo=timezone.utc),
                    reverse=True,
                )
                selected = older[: min(2, max_items)]

            for pub_dt, title, summary in selected:
                key = _normalize_title_key(title)
                if seen_keys is not None:
                    if not key or key in seen_keys:
                        continue
                    seen_keys.add(key)
                feed_entries.append(_format_news_entry(source_name, title, pub_dt, summary))
        except Exception as exc:
            print(f"ℹ️ RSS 수집 참고 ({source_name}): {exc}")

        if feed_entries:
            per_feed_lists.append(feed_entries)

    return per_feed_lists


def collect_all_news(mode: str = "daily") -> str:
    """네이버 뉴스 API와 글로벌/국내 RSS 뉴스를 최신성 필터·중복 제거 후 균형 결합합니다."""
    max_age_hours = 72 if mode == "weekly" else 36
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    seen_keys: Set[str] = set()

    rss_groups = get_rss_news(cutoff=cutoff, seen_keys=seen_keys)
    naver_items = get_naver_news(display=6, cutoff=cutoff, seen_keys=seen_keys)
    if naver_items:
        rss_groups.append(naver_items)

    # 글로벌과 국내 피드가 한쪽으로 쏠려 잘리지 않도록 라운드 로빈으로 배치
    combined: List[str] = []
    idx = 0
    while len(combined) < MAX_TOTAL_NEWS_ITEMS:
        added_in_round = False
        for group in rss_groups:
            if idx < len(group):
                combined.append(group[idx])
                added_in_round = True
                if len(combined) >= MAX_TOTAL_NEWS_ITEMS:
                    break
        if not added_in_round:
            break
        idx += 1

    if not combined:
        return "수집된 뉴스 데이터가 없습니다. (지표 중심으로 분석을 진행합니다)"
    return "\n\n".join(combined)


# =====================================================================
# 3. AI 분석 및 프롬프트 레이어 (Personal Investor Prompt & Gemini API)
# =====================================================================
def resolve_report_mode(mode: str = "auto") -> str:
    """리포트 실행 모드(daily/weekly)를 결정합니다. auto는 월·일 KST를 weekly로 매핑합니다."""
    normalized = (mode or "auto").strip().lower()
    if normalized in ("daily", "weekly"):
        return normalized
    now_kst = datetime.now(KST)
    return "weekly" if now_kst.weekday() in (0, 6) else "daily"


def build_investor_prompt(
    date_str: str,
    market_summary: str,
    news_summary: str,
    mode: str = "daily",
) -> str:
    """개인투자자 및 거시경제 브리핑 관점의 텔레그램 HTML 전용 프롬프트를 생성합니다."""
    common_rules = f"""당신은 글로벌 매크로 전략가이자 개인투자자 전담 애널리스트입니다.
시황의 숫자만 나열하지 말고 지표 간 인과관계를 쉽게 풀어 설명하며, 특정 종목 매수·매도 추천(리딩) 대신 자산배분과 리스크 관리 관점의 판단 근거를 제공합니다.

[작성 기준일]
{date_str}

[수집된 마켓 지표]
{market_summary}

[수집된 핵심 뉴스]
{news_summary}

[엄격한 작성 원칙]
1. 환각 금지: 반드시 위 [수집된 마켓 지표]와 [수집된 핵심 뉴스]에 있는 수치·사건만 근거로 작성하세요. 제공되지 않은 경제지표 발표일, 기업 실적, 정책 수치를 지어내지 마세요.
2. 시차 구분: 각 지표 끝의 [MM/DD] 기준일을 확인해 한국장(전일 15:30 마감)과 미국장·국채·원자재(당일 새벽 마감)의 시차를 구분해 해석하세요.
3. 단기 vs 추세 병행: 전일 등락(1D)뿐 아니라 최근 5거래일(5D) 추세와 10Y-2Y 금리차를 함께 해석해 일시적 변동과 추세를 구분하세요.
4. 텔레그램 HTML 전용 출력:
   - 오직 <b>, <i>, <code>, <tg-spoiler> 태그만 사용하세요.
   - 마크다운 문법(**, ##, *, _, `)은 절대 사용하지 마세요.
   - 본문 내 특수기호 &, <, > 는 HTML 태그를 제외하고 &amp;, &lt;, &gt; 로 쓰거나 한글·화살표(→, ·, vs)로 대체하세요.
5. 심층 분석 원칙: 분량 제한에 구애받지 말고, 그날의 핵심 매크로 이슈·지표 간 인과관계·반대 시나리오·자산군별 시사점을 구체적 근거와 함께 깊이 있게 해설하세요. 단, 불필요한 반복이나 미사여구는 배제하고 정보 밀도를 높게 유지하세요."""

    if mode == "weekly":
        structure = """
아래 4단계 주간 리포트 구조로 작성하세요. 각 섹션 제목은 <b>...</b>로 감싸세요.

<b>1. ⚡ 지난주 시장 3줄 요약</b>
- 지난 5거래일(5D) 추세를 중심으로 글로벌 증시 · 금리/환율 · 국내 시장 흐름을 3줄로 압축하세요.

<b>2. 📊 자산군별 주간 흐름 &amp; 매크로 진단</b>
- 주식(S&amp;P 500·나스닥·반도체·코스피), 채권/금리(10년물·2년물·10Y-2Y 금리차), 외환(DXY·원/달러), 원자재·위험자산(WTI·금·BTC)의 주간 방향성과 연결고리를 설명하세요.
- 시장 컨센서스와 반대 방향으로 움직일 수 있는 리스크 요인 1가지를 짚어주세요.

<b>3. 🗓️ 이번 주 주목할 이슈 &amp; 관전 포인트</b>
- 수집된 뉴스에서 드러난 핵심 변수(중앙은행 기조, 물가·경기, 지정학·산업 이슈)를 3가지 이내로 정리하세요. (입력에 없는 구체적 발표 날짜는 단정하지 마세요.)

<b>4. 🧭 이번 주 포트폴리오 점검 &amp; 리스크 체크</b>
- 개인투자자가 이번 주 자신의 자산 비중과 현금·환헤지 여력을 점검할 질문 1개를 던지세요.
- 바로 아래에 핵심 체크 포인트를 <tg-spoiler>...</tg-spoiler> 태그로 감싸 가려서 제공하세요."""
    else:
        structure = """
아래 5단계 데일리 모닝 브리핑 구조로 작성하세요. 각 섹션 제목은 <b>...</b>로 감싸세요.

<b>1. ⚡ 3줄 핵심 요약</b>
- 바쁜 아침 15초 만에 읽을 수 있게 글로벌 증시 · 금리/환율 · 국내 시사점을 각각 1줄씩 요약하세요.

<b>2. 🌍 글로벌 매크로 &amp; 인과관계</b>
- 증시(S&amp;P 500·나스닥·필라델피아 반도체) ↔ 금리(10년물·2년물·10Y-2Y 금리차) ↔ 달러(DXY·원/달러) ↔ 원자재·BTC(WTI·금·비트코인) 간 인과관계 사슬을 3~4개 포인트로 해설하세요.
- 기본 시나리오 외에 반대로 움직일 수 있는 대안 시나리오(리스크) 1가지를 함께 제시하세요.

<b>3. 🇰🇷 국내 시장 &amp; 자산군별 체크포인트</b>
- 밤사이 미국장·반도체·원/달러 변화가 오늘 코스피 장세와 주요 자산군(주식·채권·달러·원자재)에 주는 시사점을 정리하세요. (개별 종목 추천 금지)

<b>4. 📰 오늘의 핵심 뉴스 브리핑</b>
- 수집된 글로벌·국내 뉴스 중 가장 중요한 3~4건을 선별해, 각 건마다 "핵심 내용 → 투자자 관점 의미" 2줄로 정리하세요.

<b>5. 💡 오늘의 투자 인사이트 &amp; 점검 질문</b>
- 오늘 시황에서 짚어볼 매크로/투자 원리 1가지를 쉽게 설명하고, 내 포트폴리오에 대입해 볼 질문 1개를 제시하세요.
- 질문 바로 아래에 실전 점검 포인트를 <tg-spoiler>...</tg-spoiler> 태그로 감싸 가려서 배치하세요."""

    return f"{common_rules}\n{structure}\n"


def _score_gemini_model(model_name: str) -> Tuple[int, Tuple[int, ...], int, str]:
    """발견된 Gemini 모델을 우선순위(Flash > Pro > Lite, 최신 안정판 우선)로 정렬하기 위한 키를 반환합니다."""
    lower = model_name.lower()
    if lower == "gemini-flash-latest":
        tier = 0
    elif "flash" in lower and "lite" not in lower:
        tier = 1
    elif lower == "gemini-pro-latest" or ("pro" in lower and "lite" not in lower):
        tier = 2
    elif lower == "gemini-flash-lite-latest" or "lite" in lower:
        tier = 3
    else:
        tier = 4

    ver_match = re.search(r"gemini-(\d+(?:\.\d+)?)", lower)
    if ver_match:
        nums = tuple(-int(p) for p in ver_match.group(1).split("."))
        # 길이가 다른 버전 튜플 비교 일관성 확보 (예: 2 vs 2.5)
        version_key = nums + (0,) * max(0, 3 - len(nums))
    else:
        version_key = (0, 0, 0)

    is_unstable = 1 if ("preview" in lower or "exp" in lower) else 0
    return (tier, version_key, is_unstable, lower)


def discover_available_gemini_models(api_key: str) -> List[Tuple[str, str]]:
    """현재 API 키로 호출 가능한 텍스트 생성용 Gemini 모델을 조회하고 우선순위 순으로 정렬합니다."""
    discovered: List[Tuple[str, str]] = []
    seen_models: Set[str] = set()
    headers = {"x-goog-api-key": api_key}

    for ver in ["v1beta", "v1"]:
        list_url = f"https://generativelanguage.googleapis.com/{ver}/models"
        try:
            resp = requests.get(list_url, headers=headers, timeout=12)
            if resp.status_code != 200:
                continue
            for item in resp.json().get("models", []):
                name = item.get("name", "")
                methods = item.get("supportedGenerationMethods", [])
                if "generateContent" in methods and "gemini" in name.lower():
                    short_name = name.replace("models/", "", 1)
                    if (
                        short_name not in seen_models
                        and not any(kw in short_name.lower() for kw in EXCLUDED_MODEL_KEYWORDS)
                    ):
                        seen_models.add(short_name)
                        discovered.append((ver, short_name))
            if discovered:
                break
        except Exception as exc:
            print(f"ℹ️ Gemini 모델 목록 조회 참고 ({ver}): {exc}")

    discovered.sort(key=lambda pair: _score_gemini_model(pair[1]))
    return discovered


def generate_ai_report(prompt: str) -> str:
    """
    Google Gemini REST API를 호출하여 리포트를 생성합니다.
    가용 모델 동적 탐색 후 우선순위로 시도하며 일시적 오류는 1회 재시도합니다.
    """
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")

    attempts: List[Tuple[str, str]] = []
    if GEMINI_MODEL:
        attempts.append(("v1beta", GEMINI_MODEL))
        attempts.append(("v1", GEMINI_MODEL))

    discovered = discover_available_gemini_models(GEMINI_API_KEY)
    for pair in discovered:
        if pair not in attempts:
            attempts.append(pair)

    if not discovered:
        for model in DEFAULT_GEMINI_MODELS:
            for ver in ["v1beta", "v1"]:
                pair = (ver, model)
                if pair not in attempts:
                    attempts.append(pair)

    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.4,
            "topP": 0.9,
            "maxOutputTokens": 16384,
        },
    }

    last_error: Optional[Exception] = None
    transient_statuses = {500, 502, 503, 504}

    for api_ver, model_name in attempts:
        url = (
            f"https://generativelanguage.googleapis.com/{api_ver}/models/"
            f"{model_name}:generateContent"
        )
        for attempt_idx in range(2):
            try:
                response = requests.post(url, headers=headers, json=payload, timeout=60)
                if response.status_code in (404, 429):
                    last_error = requests.HTTPError(
                        f"HTTP {response.status_code} for {model_name}", response=response
                    )
                    print(f"ℹ️ Gemini [{api_ver}] '{model_name}' 건너뜀 (HTTP {response.status_code})")
                    break

                if response.status_code in transient_statuses and attempt_idx == 0:
                    print(
                        f"⏳ Gemini [{api_ver}] '{model_name}' 일시 오류(HTTP {response.status_code}), 5초 후 재시도..."
                    )
                    time.sleep(5)
                    continue

                response.raise_for_status()
                data = response.json()
                candidates = data.get("candidates", [])
                if not candidates:
                    break

                finish_reason = candidates[0].get("finishReason", "UNKNOWN")
                parts = candidates[0].get("content", {}).get("parts", [])
                text = "".join(
                    part.get("text", "")
                    for part in parts
                    if not part.get("thought")
                ).strip()
                if text:
                    print(
                        f"✅ Gemini [{api_ver}] '{model_name}' 모델로 AI 리포트 생성 완료! "
                        f"(finishReason={finish_reason}, 본문={len(text)}자)"
                    )
                    if finish_reason == "MAX_TOKENS":
                        print("⚠️ Gemini 출력이 maxOutputTokens 한도에 도달해 일부가 잘렸을 수 있습니다.")
                    return text
                break
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = exc
                if attempt_idx == 0:
                    print(f"⏳ Gemini [{api_ver}] '{model_name}' 네트워크/타임아웃, 5초 후 재시도: {exc}")
                    time.sleep(5)
                    continue
                print(f"ℹ️ Gemini [{api_ver}] '{model_name}' 시도 실패: {exc}")
            except Exception as exc:
                last_error = exc
                print(f"ℹ️ Gemini [{api_ver}] '{model_name}' 시도 실패: {exc}")
                break

    raise RuntimeError(
        f"사용 가능한 Gemini 모델을 찾지 못했습니다. (마지막 오류: {last_error})\n"
        f"API 키가 올바른지 Google AI Studio에서 확인해 주세요."
    )


# =====================================================================
# 4. 텔레그램 HTML 정제, 태그 안전 분할 및 전송 레이어
# =====================================================================
_VALID_TAG_RE = re.compile(r"(</?(?:b|i|code|tg-spoiler)\s*>)", re.IGNORECASE)


def sanitize_telegram_html(text: str) -> str:
    """
    AI 응답에 섞인 마크다운·비지원 HTML 태그·미이스케이프 기호(&, <, >)를 정리해
    텔레그램 HTML 파서가 오류 없이 렌더링할 수 있도록 정제하고 열린 태그를 닫습니다.
    """
    if not text:
        return ""

    cleaned = text.strip()
    # 코드펜스 래퍼 제거
    cleaned = re.sub(r"^```(?:html)?\s*\n?", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\n?```\s*$", "", cleaned)

    # 흔한 HTML 블록/서식 태그를 텔레그램 호환 태그 또는 줄바꿈으로 변환
    cleaned = re.sub(r"<(/?)strong\b[^>]*>", r"<\1b>", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<(/?)em\b[^>]*>", r"<\1i>", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</(?:p|div|h[1-6]|li|tr)>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<li\b[^>]*>", "• ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"</?(?:p|div|span|u|s|del|ins|pre|blockquote|ul|ol|h[1-6]|a|hr|table|td|th|thead|tbody)(?:\s+[^>]*)?>",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 실수로 섞인 마크다운 헤딩/굵게 변환
    cleaned = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", cleaned)

    # 허용 태그 보존 + 일반 텍스트 내 &, <, > 안전 이스케이프 + 태그 균형 보정
    tokens = _VALID_TAG_RE.split(cleaned)
    out: List[str] = []
    open_stack: List[str] = []

    for token in tokens:
        if not token:
            continue
        if _VALID_TAG_RE.fullmatch(token):
            tag_inner = token[1:-1].strip().lower()
            if tag_inner.startswith("/"):
                tag_name = tag_inner[1:].strip()
                if tag_name in open_stack:
                    while open_stack:
                        top = open_stack.pop()
                        out.append(f"</{top}>")
                        if top == tag_name:
                            break
            else:
                tag_name = tag_inner
                if tag_name in TELEGRAM_ALLOWED_TAGS:
                    open_stack.append(tag_name)
                    out.append(f"<{tag_name}>")
        else:
            out.append(html.escape(html.unescape(token), quote=False))

    while open_stack:
        out.append(f"</{open_stack.pop()}>")

    result = "".join(out)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


def _advance_tag_stack(segment: str, stack: List[str]) -> List[str]:
    """문자열 세그먼트를 통과한 뒤 열린 Telegram HTML 태그 스택의 다음 상태를 반환합니다."""
    new_stack = list(stack)
    for match in _VALID_TAG_RE.finditer(segment):
        tag_inner = match.group(1)[1:-1].strip().lower()
        if tag_inner.startswith("/"):
            tag_name = tag_inner[1:].strip()
            if tag_name in new_stack:
                while new_stack:
                    top = new_stack.pop()
                    if top == tag_name:
                        break
        else:
            if tag_inner in TELEGRAM_ALLOWED_TAGS:
                new_stack.append(tag_inner)
    return new_stack


def _build_split_units(text: str, max_length: int) -> List[Tuple[str, str]]:
    """문단(\n\n)과 <tg-spoiler>...</tg-spoiler> 블록을 우선 보존하며 (텍스트, 앞 구분자) 단위를 만듭니다."""
    units: List[Tuple[str, str]] = []
    spoiler_re = re.compile(r"(<tg-spoiler>.*?</tg-spoiler>)", re.DOTALL | re.IGNORECASE)
    segments = spoiler_re.split(text)

    for seg in segments:
        if not seg:
            continue
        if spoiler_re.fullmatch(seg) and len(seg) <= max_length - 100:
            units.append((seg, "\n\n"))
            continue

        for para in seg.split("\n\n"):
            if len(para) <= max_length - 100:
                units.append((para, "\n\n"))
            else:
                for line_idx, line in enumerate(para.split("\n")):
                    units.append((line, "\n\n" if line_idx == 0 else "\n"))
    return units


def _safe_slice_end(text: str, start: int, limit: int) -> int:
    """초과 길이 문자열을 자를 때 HTML 태그나 엔티티(&amp; 등) 중간이 잘리지 않게 조정합니다."""
    end = min(len(text), start + limit)
    if end == len(text):
        return end

    # 태그 '<...>' 내부에서 잘리는 경우 태그 시작 직전으로 후퇴
    last_lt = text.rfind("<", start, end)
    last_gt = text.rfind(">", start, end)
    if last_lt > last_gt and last_lt > start:
        return last_lt

    # HTML 엔티티 '&...;' 내부에서 잘리는 경우 '&' 직전으로 후퇴
    last_amp = text.rfind("&", start, end)
    last_semi = text.rfind(";", start, end)
    if last_amp > last_semi and end - last_amp <= 10 and last_amp > start:
        return last_amp

    return end


def split_message(text: str, max_length: int = TELEGRAM_MAX_LENGTH) -> List[str]:
    """
    텔레그램 메시지 길이 제한을 준수하되 문단·<tg-spoiler>·HTML 태그 경계를 깨뜨리지 않도록 분할합니다.
    청크 경계에서 열린 태그가 있으면 닫고 다음 청크 시작에 다시 엽니다.
    """
    if not text:
        return []

    units = _build_split_units(text, max_length=max_length)
    chunks: List[str] = []
    open_stack: List[str] = []
    current_parts: List[str] = []
    current_len = 0

    def _prefix_len(stack: List[str]) -> int:
        return sum(len(f"<{t}>") for t in stack)

    def _suffix_len(stack: List[str]) -> int:
        return sum(len(f"</{t}>") for t in stack)

    def _has_real_content() -> bool:
        reopen = "".join(f"<{t}>" for t in open_stack)
        return bool(current_parts) and (
            len(current_parts) > 1 or current_parts[0] != reopen
        )

    def _flush_current() -> None:
        nonlocal current_parts, current_len, open_stack
        if not _has_real_content():
            return
        body = "".join(current_parts)
        closing = "".join(f"</{t}>" for t in reversed(open_stack))
        candidate = (body + closing).strip()
        if _strip_html_tags(candidate).strip():
            chunks.append(candidate)
        reopen = "".join(f"<{t}>" for t in open_stack)
        current_parts = [reopen] if reopen else []
        current_len = len(reopen)

    for unit, unit_sep in units:
        # 단일 유닛 자체가 너무 긴 경우 문자 단위 안전 슬라이싱
        while True:
            has_content = _has_real_content()
            sep = unit_sep if has_content else ""
            candidate_stack = _advance_tag_stack(unit, open_stack)
            projected_len = current_len + len(sep) + len(unit) + _suffix_len(candidate_stack)

            if projected_len <= max_length:
                if sep:
                    current_parts.append(sep)
                    current_len += len(sep)
                current_parts.append(unit)
                current_len += len(unit)
                open_stack = candidate_stack
                break

            if has_content:
                _flush_current()
                continue

            # 빈 청크에서도 unit이 max_length 초과일 때 안전 분할
            avail = max(50, max_length - _prefix_len(open_stack) - _suffix_len(open_stack) - 32)
            cut = _safe_slice_end(unit, 0, avail)
            head, unit = unit[:cut], unit[cut:]
            current_parts.append(head)
            current_len += len(head)
            open_stack = _advance_tag_stack(head, open_stack)
            _flush_current()

    _flush_current()
    return [c for c in chunks if c]


def _strip_html_tags(html_text: str) -> str:
    """HTML 폴백 전송 시 태그를 벗겨 읽기 쉬운 일반 텍스트로 변환합니다."""
    plain = re.sub(r"<[^>]+>", "", html_text)
    return html.unescape(plain)


def send_telegram_message(
    text: str,
    token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> bool:
    """
    텔레그램 봇 API로 HTML 메시지를 분할 전송합니다.
    네트워크/5xx 오류는 최대 3회 재시도하고, HTML 파싱 400 오류 시 태그를 제거한 일반 텍스트로 폴백합니다.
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

    print(f"📨 텔레그램 전송 준비: 총 {len(text)}자 / {len(parts)}개 메시지 분할")
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    backoff_seconds = (2, 5)
    all_success = True

    for idx, part in enumerate(parts, start=1):
        payload = {
            "chat_id": target_chat_id,
            "text": part,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        chunk_sent = False

        for attempt in range(3):
            try:
                response = requests.post(url, json=payload, timeout=25)
                if response.status_code == 429:
                    retry_after = float(response.json().get("parameters", {}).get("retry_after", 3))
                    print(f"⏳ 텔레그램 요청 제한(429). {retry_after}초 후 재시도합니다.")
                    time.sleep(retry_after)
                    continue

                if response.status_code >= 500 and attempt < 2:
                    wait = backoff_seconds[attempt]
                    print(f"⏳ 텔레그램 서버 오류(HTTP {response.status_code}). {wait}초 후 재시도...")
                    time.sleep(wait)
                    continue

                if response.status_code == 400 and "parse_mode" in payload:
                    print(
                        f"ℹ️ 구간 {idx}/{len(parts)} HTML 전송 실패 "
                        f"(HTTP 400): {response.text}"
                    )
                    fallback_payload = {
                        "chat_id": target_chat_id,
                        "text": _strip_html_tags(part),
                        "disable_web_page_preview": True,
                    }
                    fallback_resp = requests.post(url, json=fallback_payload, timeout=25)
                    if fallback_resp.status_code == 200:
                        chunk_sent = True
                    else:
                        print(
                            f"⚠️ 구간 {idx}/{len(parts)} 폴백 전송 실패 "
                            f"(HTTP {fallback_resp.status_code}): {fallback_resp.text}"
                        )
                    break

                if response.status_code == 200:
                    chunk_sent = True
                    print(f"  ✓ 구간 {idx}/{len(parts)} 전송 완료 ({len(part)}자)")
                else:
                    print(
                        f"⚠️ 구간 {idx}/{len(parts)} 전송 실패 "
                        f"(HTTP {response.status_code}): {response.text}"
                    )
                break
            except requests.RequestException as exc:
                if attempt < 2:
                    wait = backoff_seconds[attempt]
                    print(f"⏳ 텔레그램 전송 재시도 ({attempt + 1}/3, {wait}초 대기): {exc}")
                    time.sleep(wait)
                else:
                    print(f"⚠️ 텔레그램 전송 오류 (구간 {idx}/{len(parts)}): {exc}")

        if not chunk_sent:
            all_success = False

        if idx < len(parts):
            time.sleep(1)

    return all_success


def sync_report_to_worker(
    date_str: str,
    mode: str,
    market_summary: str,
    news_summary: str,
    report_html: str,
) -> bool:
    """
    발송한 아침 리포트를 Cloudflare Worker KV(/sync-report)에 동기화해
    텔레그램 챗봇이 리포트 내용을 기억하고 후속 질문에 답할 수 있게 합니다.
    """
    if not WORKER_SYNC_URL or not REPORT_SYNC_SECRET:
        print("ℹ️ WORKER_SYNC_URL 또는 REPORT_SYNC_SECRET이 없어 Worker 동기화를 건너뜁니다.")
        return False

    payload = {
        "date": date_str,
        "mode": mode,
        "market_summary": market_summary,
        "news_summary": news_summary,
        "report": _strip_html_tags(report_html),
        "synced_at": datetime.now(KST).isoformat(),
    }
    headers = {
        "X-Report-Sync-Secret": REPORT_SYNC_SECRET,
        "Content-Type": "application/json",
    }

    for attempt in range(2):
        try:
            resp = requests.post(WORKER_SYNC_URL, json=payload, headers=headers, timeout=15)
            if resp.status_code >= 500 and attempt == 0:
                print(f"⏳ Worker 동기화 일시 오류(HTTP {resp.status_code}), 3초 후 재시도...")
                time.sleep(3)
                continue
            resp.raise_for_status()
            print("✅ Cloudflare Worker에 최신 리포트 동기화 완료!")
            return True
        except Exception as exc:
            if attempt == 0 and isinstance(exc, requests.RequestException):
                print(f"⏳ Worker 동기화 네트워크 오류, 3초 후 재시도: {exc}")
                time.sleep(3)
                continue
            print(f"⚠️ Cloudflare Worker 리포트 동기화 실패 (리포트 발송에는 영향 없음): {exc}")
            return False
    return False


def build_email_html(
    date_str: str,
    mode: str,
    market_summary: str,
    ai_body_html: str,
) -> str:
    """텔레그램과 동일한 리포트를 모바일/PC 메일 클라이언트 호환 HTML 뉴스레터로 변환합니다."""
    if mode == "weekly":
        title = f"{html.escape(date_str)} 주간 매크로 리뷰 &amp; 이번 주 투자 전략"
        badge = "WEEKLY MACRO REVIEW"
    else:
        title = f"{html.escape(date_str)} 모닝 매크로 &amp; 투자 브리핑"
        badge = "DAILY MORNING BRIEFING"

    escaped_market = html.escape(market_summary, quote=False)

    body_html = ai_body_html
    body_html = re.sub(
        r"<tg-spoiler>(.*?)</tg-spoiler>",
        (
            '<div style="margin:12px 0;padding:12px 14px;background-color:#f0f4ff;'
            'border-left:4px solid #3b66f5;border-radius:6px;color:#1e293b;">'
            '<strong style="color:#1e3a8a;">💡 체크 포인트 해설</strong><br>'
            r"\1</div>"
        ),
        body_html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    body_html = re.sub(
        r"<code>(.*?)</code>",
        (
            '<code style="background-color:#eef2f7;padding:2px 5px;border-radius:4px;'
            'font-family:Consolas,monospace;font-size:13px;color:#0f172a;">'
            r"\1</code>"
        ),
        body_html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    body_html = body_html.replace("\n", "<br>\n")
    body_html = re.sub(r"(<br>\s*)+<div ", "<div ", body_html)

    return f"""<!DOCTYPE html>
<html lang="ko">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background-color:#f5f7fa;font-family:-apple-system,BlinkMacSystemFont,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;color:#1f2937;">
  <div style="max-width:680px;margin:20px auto;background-color:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
    <div style="background-color:#111827;color:#ffffff;padding:20px 24px;">
      <div style="font-size:11px;letter-spacing:1.2px;color:#93c5fd;font-weight:700;">{badge}</div>
      <h1 style="margin:6px 0 0;font-size:20px;line-height:1.4;color:#ffffff;">📅 {title}</h1>
    </div>
    <div style="padding:20px 24px;">
      <div style="background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:14px 16px;margin-bottom:20px;">
        <div style="font-size:13px;font-weight:700;color:#0f172a;margin-bottom:8px;">📊 수집된 매크로 지표 요약</div>
        <div style="white-space:pre-line;font-size:13px;line-height:1.65;color:#334155;font-family:Consolas,'Malgun Gothic',monospace;">{escaped_market}</div>
      </div>
      <div style="font-size:15px;line-height:1.75;color:#1f2937;">
        {body_html}
      </div>
    </div>
    <div style="padding:14px 24px;background-color:#f9fafb;border-top:1px solid #e5e7eb;font-size:12px;color:#6b7280;">
      텔레그램 챗봇과 동일한 리포트가 발송되었습니다. 후속 질문은 텔레그램 채팅방에서 바로 이어서 물어보실 수 있습니다.
    </div>
  </div>
</body>
</html>"""


def send_email_report(
    date_str: str,
    mode: str,
    market_summary: str,
    ai_body_html: str,
    plain_report: str,
) -> bool:
    """
    Gmail SMTP SSL(465)로 HTML + 일반 텍스트 리포트를 발송합니다.
    이메일 설정이 없거나 전송에 실패해도 텔레그램/Worker 파이프라인은 실패시키지 않습니다.
    """
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        print("ℹ️ GMAIL_ADDRESS 또는 GMAIL_APP_PASSWORD가 없어 이메일 발송을 건너뜁니다.")
        return False

    recipients = [
        addr.strip()
        for addr in (EMAIL_TO or GMAIL_ADDRESS).split(",")
        if addr.strip()
    ]
    if not recipients:
        print("ℹ️ 수신 이메일 주소가 비어 있어 이메일 발송을 건너뜁니다.")
        return False

    subject = (
        f"[주간 매크로 리뷰 & 투자 전략] {date_str}"
        if mode == "weekly"
        else f"[모닝 매크로 & 투자 브리핑] {date_str}"
    )
    email_html = build_email_html(date_str, mode, market_summary, ai_body_html)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(plain_report, "plain", "utf-8"))
    msg.attach(MIMEText(email_html, "html", "utf-8"))

    for attempt in range(2):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
                server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
                server.sendmail(GMAIL_ADDRESS, recipients, msg.as_string())
            print(f"✅ Gmail 리포트 발송 완료! (수신: {', '.join(recipients)})")
            return True
        except smtplib.SMTPAuthenticationError as exc:
            print(f"⚠️ Gmail 인증 실패 (앱 비밀번호 16자리를 확인하세요): {exc}")
            return False
        except (smtplib.SMTPException, OSError) as exc:
            if attempt == 0:
                print(f"⏳ Gmail 전송 일시 오류, 3초 후 재시도: {exc}")
                time.sleep(3)
                continue
            print(f"⚠️ 이메일 발송 실패 (텔레그램 발송에는 영향 없음): {exc}")
            return False
    return False


# =====================================================================
# 5. 메인 파이프라인 실행 및 검증 모드 (--dry-run / --fetch-only)
# =====================================================================
def get_kst_date_str() -> str:
    """한국 표준시(KST, UTC+9) 기준 오늘 날짜 문자열을 반환합니다."""
    now_kst = datetime.now(KST)
    weekdays = ["월", "화", "수", "목", "금", "토", "일"]
    return now_kst.strftime(f"%Y년 %m월 %d일 ({weekdays[now_kst.weekday()]})")


def _build_report_header(date_str: str, market_summary: str, mode: str) -> str:
    """HTML 이스케이프가 적용된 텔레그램 리포트 상단 헤더를 생성합니다."""
    if mode == "weekly":
        title = f"📅 <b>{html.escape(date_str)} 주간 매크로 리뷰 &amp; 이번 주 투자 전략</b>"
    else:
        title = f"📅 <b>{html.escape(date_str)} 모닝 매크로 &amp; 투자 브리핑</b>"

    escaped_market = html.escape(market_summary, quote=False)
    return f"{title}\n\n<b>[수집된 매크로 지표 요약]</b>\n{escaped_market}\n\n"


def _build_sample_market_summary() -> str:
    """--dry-run 검증용 샘플 마켓 지표 문자열을 생성합니다."""
    return "\n\n".join(
        [
            "\n".join(
                [
                    "[증시 & 심리]",
                    format_market_metric("🇺🇸 S&P 500", "^GSPC", 6910.39, 6865.20, 6820.10, "11/21"),
                    format_market_metric("💻 나스닥", "^IXIC", 22617.73, 22480.50, 22310.00, "11/21"),
                    format_market_metric("🔌 필라델피아 반도체", "^SOX", 8408.59, 8310.12, 8195.40, "11/21"),
                    format_market_metric("🇰🇷 코스피", "^KS11", 4869.96, 4895.10, 4840.20, "11/20"),
                    format_market_metric("📊 VIX (공포지수)", "^VIX", 35.89, 33.40, 29.80, "11/21"),
                ]
            ),
            "\n".join(
                [
                    "[금리]",
                    format_market_metric("🇺🇸 미 국채 10년물", "US10Y", 4.92, 5.04, 5.15, "11/20"),
                    format_market_metric("🇺🇸 미 국채 2년물", "US2Y", 4.63, 4.76, 4.82, "11/20"),
                    format_yield_spread(4.92, 5.04, 4.63, 4.76, label="10Y-2Y 금리차") or "",
                ]
            ),
            "\n".join(
                [
                    "[외환]",
                    format_market_metric("💵 달러 인덱스 (DXY)", "DX-Y.NYB", 103.81, 103.42, 102.95, "11/21"),
                    format_market_metric("🇰🇷 원/달러 환율", "KRW=X", 1337.80, 1341.20, 1348.50, "11/21"),
                ]
            ),
            "\n".join(
                [
                    "[원자재 & 위험자산]",
                    format_market_metric("🛢️ WTI 국제유가", "CL=F", 83.41, 81.90, 79.80, "11/21"),
                    format_market_metric("🥇 금 선물", "GC=F", 3515.40, 3492.00, 3440.10, "11/21"),
                    format_market_metric("₿ 비트코인 (BTC)", "BTC-USD", 60906.0, 61450.0, 63200.0, "11/22"),
                ]
            ),
        ]
    )


def _build_sample_report_body(mode: str) -> str:
    """API 키 없이 --dry-run 실행 시 사용할 샘플 HTML 본문을 반환합니다."""
    if mode == "weekly":
        return (
            "<b>1. ⚡ 지난주 시장 3줄 요약</b>\n"
            "- 미 국채 10년물 금리(-23bp)와 2년물 금리(-19bp)가 동반 하락하는 가운데 VIX가 상승하며 성장주 변동성이 확대됐습니다.\n"
            "- 장단기 금리차(10Y-2Y)는 +0.29%p(+1.0bp) 정상 상태를 유지하며 완만한 스티프닝 흐름을 보였습니다.\n"
            "- 반도체 지수는 견조했으나 변동성 경계로 국내 증시는 숨고르기를 거쳤습니다.\n\n"
            "<b>2. 📊 자산군별 주간 흐름 &amp; 매크로 진단</b>\n"
            "- 달러 강세(DXY 5D +0.8%)와 안전자산(금 +2.2%) 강세 속에 비트코인(-3.6%)은 조정을 받았습니다.\n"
            "- 반대 시나리오: 유가 상승세가 이어질 경우 완화되던 장기물 금리가 다시 반등할 여지가 있습니다.\n\n"
            "<b>3. 🗓️ 이번 주 주목할 이슈 &amp; 관전 포인트</b>\n"
            "- 연준 인사들의 물가·금리 발언 톤, 달러 인덱스 104선 돌파 여부, 국내 수출주 수급 확인.\n\n"
            "<b>4. 🧭 이번 주 포트폴리오 점검 &amp; 리스크 체크</b>\n"
            "- VIX가 30선을 웃도는 변동성 구간에서 내 현금성 자산과 채권 듀레이션 비중은 적절한가요?\n"
            "<tg-spoiler>체크 포인트: 변동성 급등기에는 레버리지 축소 + 분할 리밸런싱 기준(예: 현금 15~20% 확보 여부)을 사전에 점검하는 것이 유효합니다.</tg-spoiler>"
        )

    return (
        "<b>1. ⚡ 3줄 핵심 요약</b>\n"
        "- 미국 증시는 반도체 견조세 속에 올랐으나 VIX 상승(35.89) 부담이 상존했습니다.\n"
        "- 미 국채 10년물(-12.0bp)과 2년물(-13.0bp)이 동반 하락하며 10Y-2Y 금리차는 +0.29%p(+1.0bp)를 기록했습니다.\n"
        "- DXY 강세(103.81)에도 원/달러는 1,337원대 흐름으로 전일 코스피 마감 이후 대외 변수를 주시해야 합니다.\n\n"
        "<b>2. 🌍 글로벌 매크로 &amp; 인과관계</b>\n"
        "- VIX 급등으로 안전자산 선호(국채·금 매수)가 유입되며 미 국채 금리가 하락(4.92%)했습니다.\n"
        "- 반대 시나리오: 유가 상승(WTI +1.84%)이 인플레이션 경계를 자극하면 금리가 재상승할 수 있습니다.\n\n"
        "<b>3. 🇰🇷 국내 시장 &amp; 자산군별 체크포인트</b>\n"
        "- 필라델피아 반도체 강세는 국내 대형 수출주에 우호적이나, VIX 35대 경계감으로 변동성 관리가 필요합니다.\n\n"
        "<b>4. 📰 오늘의 핵심 뉴스 브리핑</b>\n"
        "- 유가·변동성 확대 → 투자자 관점: 장기채 vs 단기채 듀레이션 조절 점검\n\n"
        "<b>5. 💡 오늘의 투자 인사이트 &amp; 점검 질문</b>\n"
        "- 원/달러 환율 변동성과 달러 인덱스(DXY)의 방향이 엇갈릴 때 내 포트폴리오의 환노출 비중은 적절한가요?\n"
        "<tg-spoiler>체크 포인트: 미국 주식/ETF 보유 비중이 높다면 원화 강세 전환 시 환차손이 발생할 수 있으므로, 원화 자산과 달러 자산의 목표 비율을 미리 정해 두는 것이 좋습니다.</tg-spoiler>"
    )


def run_pipeline(
    dry_run: bool = False,
    fetch_only: bool = False,
    mode: str = "auto",
) -> str:
    """전체 수집 -> 프롬프트 구성 -> AI 리포트 생성 -> 텔레그램 발송 파이프라인을 실행합니다."""
    _configure_console_utf8()
    resolved_mode = resolve_report_mode(mode)
    date_str = get_kst_date_str()
    print(f"🚀 [{date_str}] 텔레그램 AI 투자·매크로 봇 시작 (mode={resolved_mode})")

    if not dry_run and not fetch_only:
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
        print("🧪 [Dry-Run 모드] 샘플 데이터로 지표·프롬프트·HTML 정제·분할 로직을 검증합니다.")
        market_summary = _build_sample_market_summary()
        news_summary = (
            "[CNBC Economy | 11/22 00:04] Tech outages are fueling a new doomsday economy\n"
            "  - 요약: 기술 인프라 장애 우려가 시장 변동성과 리스크 프리미엄을 자극하고 있습니다.\n\n"
            "[한국경제 금융 | 11/22 18:13] \"금융위기 확률 40%\" 월가서 커지는 경고 목소리"
        )
    else:
        print("1️⃣ 글로벌 및 국내 매크로 마켓 데이터 수집 중...")
        market_summary = get_market_data()
        print("2️⃣ CNBC · 연합뉴스 · 한국경제 · Google News 최신 기사 수집 중...")
        news_summary = collect_all_news(mode=resolved_mode)

    prompt = build_investor_prompt(date_str, market_summary, news_summary, mode=resolved_mode)

    if fetch_only:
        print("✅ [Fetch-Only 완료] 실제 지표 및 뉴스 수집 결과를 반환합니다.")
        return (
            f"=== [수집된 마켓 지표] ===\n{market_summary}\n\n"
            f"=== [수집된 핵심 뉴스] ===\n{news_summary}\n\n"
            f"=== [생성된 프롬프트 길이: {len(prompt)}자] ==="
        )

    header = _build_report_header(date_str, market_summary, mode=resolved_mode)
    if dry_run and not GEMINI_API_KEY:
        ai_body = _build_sample_report_body(mode=resolved_mode)
    else:
        print("3️⃣ Google Gemini AI 분석 리포트 생성 중...")
        ai_body = generate_ai_report(prompt)

    sanitized_ai_body = sanitize_telegram_html(ai_body)
    report = sanitize_telegram_html(header + sanitized_ai_body)

    if dry_run:
        chunks = split_message(report, max_length=TELEGRAM_MAX_LENGTH)
        email_html = build_email_html(date_str, resolved_mode, market_summary, sanitized_ai_body)
        print(
            f"✅ [Dry-Run 완료] 생성 길이: {len(report)}자 (분할: {len(chunks)}개, "
            f"이메일 HTML: {len(email_html)}자)"
        )
        return report

    print("4️⃣ 텔레그램 메시지 전송 중...")
    if not send_telegram_message(report):
        raise RuntimeError(
            "텔레그램 메시지 전송에 실패했습니다. "
            "TELEGRAM_TOKEN, TELEGRAM_CHAT_ID 및 봇과의 대화 시작(/start) 여부를 확인해 주세요."
        )
    print("✅ 텔레그램 AI 투자·매크로 리포트 발송 완료!")
    sync_report_to_worker(date_str, resolved_mode, market_summary, news_summary, report)
    send_email_report(
        date_str,
        resolved_mode,
        market_summary,
        sanitized_ai_body,
        _strip_html_tags(report),
    )
    return report


if __name__ == "__main__":
    _configure_console_utf8()
    parser = argparse.ArgumentParser(description="텔레그램 기반 개인투자·매크로 AI 분석 봇")
    parser.add_argument(
        "--mode",
        choices=("auto", "daily", "weekly"),
        default="auto",
        help="리포트 모드 선택 (auto: 화~토 daily / 월·일 weekly)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="외부 API 호출 없이 로컬에서 지표 포맷팅·HTML 정제·분할 로직을 검증합니다.",
    )
    parser.add_argument(
        "--fetch-only",
        action="store_true",
        help="실제 Yahoo Finance 지표와 RSS 뉴스 수집 결과만 확인합니다 (Gemini/Telegram 미호출).",
    )
    args = parser.parse_args()
    output = run_pipeline(dry_run=args.dry_run, fetch_only=args.fetch_only, mode=args.mode)
    if args.dry_run or args.fetch_only:
        print("\n" + "=" * 60)
        print(output)
        print("=" * 60)
