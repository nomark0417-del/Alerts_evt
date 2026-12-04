"""
텔레그램 기반 글로벌 매크로 · IB 리서치 스타일 데일리/주간 리포트 봇 (main.py)

특징:
- 글로벌/국내 핵심 매크로 지표 24종(1D/5D/1M 변동 + 200일선 괴리 + 52주 고점 대비/백분위 + 크레딧·구리/금 비율·금리차) 수집
- 미 연준(Fed)·한국은행 1차 정책 RSS(엄격 최신 필터) + CNBC · 연합뉴스 · 한국경제 · Google News + 네이버 뉴스 연동
- IB 리서치 프레임(레짐 진단 · 크로스애셋 괴리 · Base/Risk 트리거 · 한국 전이 경로) 기반 데일리/주간 프롬프트 분기
- Gemini 가용 모델 동적 탐색·우선순위 정렬(Pro 우선, Flash 자동 폴백) 및 일시적 오류 재시도
- 텔레그램 HTML 전용 포맷(스포일러 <tg-spoiler> 지원), 태그 안전 분할, Gmail HTML 뉴스레터·Worker 동기화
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
FRED_API_KEY = _clean_env("FRED_API_KEY")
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

# 탐색 실패 시 사용할 예비 Gemini 모델 목록 (깊은 매크로 추론을 위해 Pro 우선)
DEFAULT_GEMINI_MODELS: List[str] = [
    "gemini-2.5-pro",
    "gemini-pro-latest",
    "gemini-2.5-flash",
    "gemini-flash-latest",
    "gemini-2.0-flash",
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

# 수집 대상 매크로 지표 그룹 ([금리 & 변동성]의 국채금리는 미 재무부 공식 수익률곡선 우선 수집)
MARKET_GROUPS: List[Tuple[str, List[Tuple[str, str]]]] = [
    (
        "[증시 & 시장폭]",
        [
            ("🇺🇸 S&P 500", "^GSPC"),
            ("🇺🇸 S&P500 동일가중", "RSP"),
            ("💻 나스닥", "^IXIC"),
            ("🧩 러셀 2000 (IWM)", "IWM"),
            ("🔌 필라델피아 반도체", "^SOX"),
            ("🇰🇷 코스피", "^KS11"),
            ("🇰🇷 MSCI 한국 ETF", "EWY"),
        ],
    ),
    (
        "[섹터 로테이션 (미국)]",
        [
            ("⚙️ 기술 (XLK)", "XLK"),
            ("🏦 금융 (XLF)", "XLF"),
            ("⛽ 에너지 (XLE)", "XLE"),
            ("🛡️ 유틸리티 (XLU)", "XLU"),
        ],
    ),
    (
        "[금리 & 변동성]",
        [
            ("💧 물가연동채 (TIP)", "TIP"),
            ("📊 주식 변동성 (VIX)", "^VIX"),
            ("📉 채권 변동성 (MOVE)", "^MOVE"),
        ],
    ),
    (
        "[크레딧 (신용 리스크)]",
        [
            ("⚠️ 하이일드 채권 (HYG)", "HYG"),
            ("🏛️ 투자등급 채권 (LQD)", "LQD"),
        ],
    ),
    (
        "[외환]",
        [
            ("💵 달러 인덱스 (DXY)", "DX-Y.NYB"),
            ("🇰🇷 원/달러 환율", "KRW=X"),
            ("🇯🇵 달러/엔 환율", "JPY=X"),
            ("🇨🇳 달러/위안 (역내)", "CNY=X"),
        ],
    ),
    (
        "[원자재 & 위험자산]",
        [
            ("🛢️ WTI 국제유가", "CL=F"),
            ("🥇 금 선물", "GC=F"),
            ("🔩 구리 선물", "HG=F"),
            ("₿ 비트코인 (BTC)", "BTC-USD"),
        ],
    ),
]

RATE_TICKERS = {"^TNX", "^IRX", "US10Y", "US2Y", "US10Y_REAL", "US10Y_BEI", "HY_OAS"}
ECONOMIC_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
VOLATILITY_TICKERS = {"^VIX", "^MOVE"}
CONTINUOUS_TICKERS = {"DX-Y.NYB", "KRW=X", "JPY=X", "CNY=X", "CL=F", "GC=F", "HG=F", "BTC-USD"}
US_EQUITY_TICKERS = {
    "^GSPC",
    "RSP",
    "^IXIC",
    "IWM",
    "^SOX",
    "EWY",
    "XLK",
    "XLF",
    "XLE",
    "XLU",
    "TIP",
    "HYG",
    "LQD",
    "^VIX",
    "^MOVE",
}

# 네이버 뉴스 검색어 (네이버 검색 API는 OR 대신 공백 포함 '|' 연산자 사용)
NAVER_NEWS_QUERY = "미국증시 | 코스피 | 환율 | 기준금리 | 국채금리"

# 검증된 1차 정책/글로벌/국내 RSS 피드:
# (출처명, URL, 최대 수집 건수, Google News 여부, strict_cutoff 여부)
# strict_cutoff=True인 1차 정책 소스는 cutoff 이내 신규 발표가 있을 때만 포함합니다.
RSS_FEEDS: List[Tuple[str, str, int, bool, bool]] = [
    (
        "연준 보도자료 (Fed)",
        "https://www.federalreserve.gov/feeds/press_monetary.xml",
        2,
        False,
        True,
    ),
    (
        "연준 위원 연설 (Fed)",
        "https://www.federalreserve.gov/feeds/speeches.xml",
        2,
        False,
        True,
    ),
    (
        "한국은행 보도자료",
        "https://www.bok.or.kr/portal/bbs/B0000501/news.rss",
        2,
        False,
        True,
    ),
    (
        "한국은행 금통위 의사록",
        "https://www.bok.or.kr/portal/bbs/B0000245/news.rss",
        1,
        False,
        True,
    ),
    (
        "CNBC Economy",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
        3,
        False,
        False,
    ),
    (
        "CNBC Finance",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664",
        2,
        False,
        False,
    ),
    (
        "Google News 글로벌 매크로",
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote("Federal Reserve OR Treasury yield OR S&P 500 OR inflation when:1d")
        + "&hl=en-US&gl=US&ceid=US:en",
        3,
        True,
        False,
    ),
    (
        "연합뉴스 마켓",
        "https://www.yna.co.kr/rss/market.xml",
        3,
        False,
        False,
    ),
    (
        "연합뉴스 경제",
        "https://www.yna.co.kr/rss/economy.xml",
        2,
        False,
        False,
    ),
    (
        "한국경제 금융",
        "https://www.hankyung.com/feed/finance",
        2,
        False,
        False,
    ),
    (
        "Google News 국내 경제",
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote("기준금리 OR 환율 OR 코스피 OR 미국증시 OR 국채금리 when:1d")
        + "&hl=ko&gl=KR&ceid=KR:ko",
        2,
        True,
        False,
    ),
]

TELEGRAM_MAX_LENGTH = 3800
MAX_TOTAL_NEWS_ITEMS = 18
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
    *,
    prev_20d: Optional[float] = None,
    ma_200: Optional[float] = None,
    high_52w: Optional[float] = None,
    pct_rank_1y: Optional[float] = None,
) -> str:
    """개별 지표의 현재가, 1D/5D/1M 변동, 200일선 괴리·52주 고점 대비(또는 1Y 백분위) 및 기준 시점을 포맷팅합니다."""
    date_part = f" [{as_of}]" if as_of else ""
    if previous == 0:
        val_fmt = f"{current:,.0f}" if ticker == "BTC-USD" else f"{current:,.2f}"
        return f"- {name}: {val_fmt} (변동 데이터 없음){date_part}"

    extra_parts: List[str] = []

    if ticker in RATE_TICKERS:
        bp = (current - previous) * 100
        sign = "+" if bp > 0 else ""
        if prev_5d is not None:
            bp5 = (current - prev_5d) * 100
            sign5 = "+" if bp5 > 0 else ""
            extra_parts.append(f"5D {sign5}{bp5:.0f}bp")
        if prev_20d is not None:
            bp20 = (current - prev_20d) * 100
            sign20 = "+" if bp20 > 0 else ""
            extra_parts.append(f"1M {sign20}{bp20:.0f}bp")
        trend_str = f" | {' | '.join(extra_parts)}" if extra_parts else ""
        return f"- {name}: {current:.2f}% ({sign}{bp:.1f}bp{trend_str}){date_part}"

    val_str = f"{current:,.0f}" if ticker == "BTC-USD" else f"{current:,.2f}"
    pct = ((current - previous) / previous) * 100
    sign = "+" if pct > 0 else ""

    if prev_5d is not None and prev_5d != 0:
        pct5 = ((current - prev_5d) / prev_5d) * 100
        sign5 = "+" if pct5 > 0 else ""
        extra_parts.append(f"5D {sign5}{pct5:,.1f}%")
    if prev_20d is not None and prev_20d != 0:
        pct20 = ((current - prev_20d) / prev_20d) * 100
        sign20 = "+" if pct20 > 0 else ""
        extra_parts.append(f"1M {sign20}{pct20:,.1f}%")

    if ticker in VOLATILITY_TICKERS:
        if pct_rank_1y is not None:
            extra_parts.append(f"1Y백분위 {pct_rank_1y:.0f}%")
    else:
        if ma_200 is not None and ma_200 != 0:
            ma_gap = ((current - ma_200) / ma_200) * 100
            sign_ma = "+" if ma_gap > 0 else ""
            extra_parts.append(f"200MA {sign_ma}{ma_gap:,.1f}%")
        if high_52w is not None and high_52w != 0:
            dd_52w = ((current - high_52w) / high_52w) * 100
            if abs(dd_52w) < 0.05:
                dd_52w = 0.0
            extra_parts.append(f"52W고 {dd_52w:,.1f}%")

    trend_str = f" | {' | '.join(extra_parts)}" if extra_parts else ""
    return f"- {name}: {val_str} ({sign}{pct:,.2f}%{trend_str}){date_part}"


def _format_ratio_signal(
    label: str,
    num_stats: Optional[Dict[str, object]],
    den_stats: Optional[Dict[str, object]],
    pos_tag: str,
    neg_tag: str,
) -> Optional[str]:
    """두 자산 가격의 비율 변화(1D/5D)로 크로스-애셋 상대강도 시그널을 계산합니다. 기준일이 다르면 오비교를 방지합니다."""
    if not num_stats or not den_stats:
        return None
    n_date = num_stats.get("bar_date")
    d_date = den_stats.get("bar_date")
    if isinstance(n_date, date) and isinstance(d_date, date) and n_date != d_date:
        return (
            f"- 📐 {label}: 기준일 불일치"
            f"({n_date.strftime('%m/%d')} vs {d_date.strftime('%m/%d')})로 1D 비교 보류"
        )

    n_curr = num_stats.get("current")
    n_prev = num_stats.get("previous")
    d_curr = den_stats.get("current")
    d_prev = den_stats.get("previous")
    if not (
        isinstance(n_curr, (int, float))
        and isinstance(n_prev, (int, float))
        and isinstance(d_curr, (int, float))
        and isinstance(d_prev, (int, float))
        and n_curr
        and n_prev
        and d_curr
        and d_prev
    ):
        return None

    r_curr = float(n_curr) / float(d_curr)
    r_prev = float(n_prev) / float(d_prev)
    if r_prev == 0:
        return None
    pct_1d = ((r_curr - r_prev) / r_prev) * 100
    sign_1d = "+" if pct_1d > 0 else ""

    parts = [f"1D {sign_1d}{pct_1d:.2f}%"]
    n_5d = num_stats.get("prev_5d")
    d_5d = den_stats.get("prev_5d")
    if isinstance(n_5d, (int, float)) and isinstance(d_5d, (int, float)) and n_5d and d_5d:
        r_5d = float(n_5d) / float(d_5d)
        if r_5d != 0:
            pct_5d = ((r_curr - r_5d) / r_5d) * 100
            sign_5d = "+" if pct_5d > 0 else ""
            parts.append(f"5D {sign_5d}{pct_5d:.2f}%")

    regime_hint = pos_tag if pct_1d >= 0 else neg_tag
    return f"- 📐 {label}: {' | '.join(parts)} ({regime_hint})"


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
        if len(rows) < 30:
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


def _fetch_treasury_real_csv_year(year: int) -> List[Tuple[datetime, float]]:
    """미 재무부 공식 일별 실질수익률곡선 CSV에서 지정 연도의 (날짜, 10년 실질금리) 행을 파싱합니다."""
    url = (
        f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
        f"daily-treasury-rates.csv/{year}/all"
        f"?type=daily_treasury_real_yield_curve&field_tdr_date_value={year}&page&_format=csv"
    )
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    resp = requests.get(url, headers=headers, timeout=10)
    resp.raise_for_status()

    rows: List[Tuple[datetime, float]] = []
    reader = csv.DictReader(io.StringIO(resp.text))
    for row in reader:
        date_raw = (row.get("Date") or "").strip()
        y10_raw = (row.get("10 YR") or row.get("10 Yr") or "").strip()
        if not date_raw or not y10_raw:
            continue
        try:
            dt = datetime.strptime(date_raw, "%m/%d/%Y")
            rows.append((dt, float(y10_raw)))
        except ValueError:
            continue
    return rows


def get_us_treasury_real_yields() -> Optional[List[Tuple[date, float]]]:
    """미 재무부 공식 CSV에서 10년 실질금리(TIPS) 시계열(시간 오름차순)을 조회합니다."""
    current_year = datetime.now(KST).year
    try:
        rows = _fetch_treasury_real_csv_year(current_year)
        if len(rows) < 30:
            try:
                rows.extend(_fetch_treasury_real_csv_year(current_year - 1))
            except Exception as exc:
                print(f"ℹ️ 미 재무부 전년({current_year - 1}) 실질금리 보완 생략: {exc}")

        by_date: Dict[datetime, float] = {dt: val for dt, val in rows}
        ordered = sorted(by_date.items(), key=lambda item: item[0])
        if len(ordered) < 2:
            return None
        return [(dt.date(), val) for dt, val in ordered]
    except Exception as exc:
        print(f"ℹ️ 미 재무부 공식 실질금리 조회 생략: {exc}")
        return None


def get_fred_series(series_id: str, limit: int = 30) -> Optional[List[Tuple[date, float]]]:
    """FRED_API_KEY가 설정된 경우 공식 FRED JSON API로 거시 시계열(시간 오름차순)을 조회합니다."""
    if not FRED_API_KEY:
        return None
    url = "https://api.stlouisfed.org/fred/series/observations"
    params = {
        "series_id": series_id,
        "api_key": FRED_API_KEY,
        "file_type": "json",
        "sort_order": "desc",
        "limit": limit,
    }
    try:
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        observations = resp.json().get("observations", [])
        rows: List[Tuple[date, float]] = []
        for obs in observations:
            raw_val = (obs.get("value") or "").strip()
            raw_date = (obs.get("date") or "").strip()
            if not raw_val or raw_val == "." or not raw_date:
                continue
            try:
                rows.append((date.fromisoformat(raw_date), float(raw_val)))
            except ValueError:
                continue
        rows.sort(key=lambda item: item[0])
        return rows if len(rows) >= 2 else None
    except Exception as exc:
        print(f"ℹ️ FRED({series_id}) 조회 참고: {exc}")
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


def _extract_regular_market_point(
    ticker_obj: object,
    fallback_tz: timezone,
) -> Tuple[Optional[date], Optional[float]]:
    """yfinance history_metadata에서 일봉 반영 전 최신 정규장 종가(regularMarketPrice/Time)를 추출합니다."""
    try:
        meta = ticker_obj.get_history_metadata()  # type: ignore[attr-defined]
        if not hasattr(meta, "get"):
            return None, None
        reg_price = meta.get("regularMarketPrice")
        reg_time = meta.get("regularMarketTime")
        if reg_price is None or reg_time is None:
            return None, None
        price_val = float(reg_price)
        if price_val <= 0:
            return None, None

        if isinstance(reg_time, datetime):
            reg_dt = reg_time
        elif isinstance(reg_time, (int, float)):
            reg_dt = datetime.fromtimestamp(float(reg_time), timezone.utc).astimezone(fallback_tz)
        else:
            return None, None
        return reg_dt.date(), price_val
    except Exception:
        return None, None


def _format_yfinance_as_of(ticker: str, bar_date: date, now_utc: datetime) -> str:
    """티커 성격(정규장 지수 vs 24시간 실시간)과 장 마감 여부에 맞춰 기준 시점 라벨을 생성합니다."""
    if ticker in CONTINUOUS_TICKERS:
        return f"KST {now_utc.astimezone(KST).strftime('%m/%d %H:%M')} 실시간"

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
) -> Tuple[str, Optional[Dict[str, object]]]:
    """단일 Yahoo Finance 티커의 1년 시계열을 수집해 1D/5D/1M/200MA/52W 위치 및 요약 수치를 반환합니다."""
    try:
        tk = yf.Ticker(ticker)
        hist = tk.history(period="1y")
        closes = hist["Close"].dropna()
        now_utc = datetime.now(timezone.utc)

        values = [float(v) for v in closes.tolist()]
        last_bar_date: Optional[date] = closes.index[-1].date() if len(closes) >= 1 else None

        # 미국 정규장 ETF/지수는 장 마감 직후 일봉(history)에 당일 종가가 늦게 붙는 경우가 있어
        # 동일 응답의 history_metadata(regularMarketPrice/Time)가 더 최신이면 당일 종가를 보정합니다.
        if ticker in US_EQUITY_TICKERS and last_bar_date is not None:
            reg_date, reg_price = _extract_regular_market_point(tk, US_EASTERN)
            if reg_date is not None and reg_price is not None and reg_date > last_bar_date:
                values.append(reg_price)
                last_bar_date = reg_date

        if len(values) >= 2 and last_bar_date is not None:
            current = values[-1]
            previous = values[-2]
            prev_5d = values[-6] if len(values) >= 6 else None
            prev_20d = values[-21] if len(values) >= 21 else None
            ma_200 = (sum(values[-200:]) / 200.0) if len(values) >= 200 else (
                (sum(values) / len(values)) if len(values) >= 180 else None
            )
            high_52w = max(values) if len(values) >= 60 else None
            pct_rank_1y = (
                (sum(1 for v in values if v <= current) / len(values)) * 100.0
                if (ticker in VOLATILITY_TICKERS and len(values) >= 60)
                else None
            )
            as_of = _format_yfinance_as_of(ticker, last_bar_date, now_utc)
            line = format_market_metric(
                name,
                ticker,
                current,
                previous,
                prev_5d,
                as_of,
                prev_20d=prev_20d,
                ma_200=ma_200,
                high_52w=high_52w,
                pct_rank_1y=pct_rank_1y,
            )
            return line, {
                "current": current,
                "previous": previous,
                "prev_5d": prev_5d,
                "bar_date": last_bar_date,
            }
        if len(values) == 1 and last_bar_date is not None:
            current = values[-1]
            as_of = _format_yfinance_as_of(ticker, last_bar_date, now_utc)
            val_str = f"{current:.2f}%" if ticker in RATE_TICKERS else f"{current:,.2f}"
            return f"- {name}: {val_str} (전일 비교 데이터 부족) [{as_of}]", None
        return f"- {name}: 데이터 수신 없음", None
    except Exception as exc:
        return f"- {name}: 수집 오류 ({exc})", None


def _build_rates_section(extra_tickers: Optional[List[Tuple[str, str]]] = None) -> List[str]:
    """[금리 & 변동성] 섹션을 구성합니다. 미 재무부 10Y/2Y를 우선 사용하고, 미갱신 시 Yahoo ^TNX로 당일 변화를 보완합니다."""
    lines = ["[금리 & 변동성]"]
    treasury = get_us_treasury_yields()
    if treasury and len(treasury.get("US10Y", [])) >= 2 and len(treasury.get("US2Y", [])) >= 2:
        expected_us = _expected_us_close_date()
        is_stale = False
        for label, key in [("🇺🇸 미 국채 10년물", "US10Y"), ("🇺🇸 미 국채 2년물", "US2Y")]:
            series = treasury[key]
            latest_dt, curr = series[-1]
            _, prev = series[-2]
            prev_5d = series[-6][1] if len(series) >= 6 else None
            prev_20d = series[-21][1] if len(series) >= 21 else None
            if latest_dt < expected_us:
                is_stale = True
                as_of = f"{latest_dt.strftime('%m/%d')} 마감·미갱신(직전일)"
            else:
                as_of = f"{latest_dt.strftime('%m/%d')} 마감"
            lines.append(
                format_market_metric(label, key, curr, prev, prev_5d, as_of, prev_20d=prev_20d)
            )

        us10y_curr, us10y_prev = treasury["US10Y"][-1][1], treasury["US10Y"][-2][1]
        us2y_curr, us2y_prev = treasury["US2Y"][-1][1], treasury["US2Y"][-2][1]
        spread_line = format_yield_spread(
            us10y_curr, us10y_prev, us2y_curr, us2y_prev, label="10Y-2Y 금리차"
        )
        if spread_line:
            lines.append(spread_line)

        # 미 재무부 공식 10년 실질금리(TIPS) 및 기대인플레이션(BEI = 명목 - 실질) 분해
        real_series = get_us_treasury_real_yields()
        if real_series and len(real_series) >= 2:
            r_dt, r_curr = real_series[-1]
            _, r_prev = real_series[-2]
            r_5d = real_series[-6][1] if len(real_series) >= 6 else None
            r_20d = real_series[-21][1] if len(real_series) >= 21 else None
            r_as_of = (
                f"{r_dt.strftime('%m/%d')} 마감·미갱신(직전일)"
                if r_dt < expected_us
                else f"{r_dt.strftime('%m/%d')} 마감"
            )
            lines.append(
                format_market_metric(
                    "🇺🇸 미 국채 10년 실질금리 (TIPS)",
                    "US10Y_REAL",
                    r_curr,
                    r_prev,
                    r_5d,
                    r_as_of,
                    prev_20d=r_20d,
                )
            )

            nom_map = {dt: val for dt, val in treasury["US10Y"]}
            real_map = {dt: val for dt, val in real_series}
            common_dates = sorted(set(nom_map.keys()) & set(real_map.keys()))
            if len(common_dates) >= 2:
                bei_series = [(dt, round(nom_map[dt] - real_map[dt], 2)) for dt in common_dates]
                b_dt, b_curr = bei_series[-1]
                _, b_prev = bei_series[-2]
                b_5d = bei_series[-6][1] if len(bei_series) >= 6 else None
                b_20d = bei_series[-21][1] if len(bei_series) >= 21 else None
                b_as_of = (
                    f"{b_dt.strftime('%m/%d')} 마감·미갱신(직전일)"
                    if b_dt < expected_us
                    else f"{b_dt.strftime('%m/%d')} 마감"
                )
                lines.append(
                    format_market_metric(
                        "🔥 10년 기대인플레이션 (BEI)",
                        "US10Y_BEI",
                        b_curr,
                        b_prev,
                        b_5d,
                        b_as_of,
                        prev_20d=b_20d,
                    )
                )

        if is_stale:
            tnx_line, _ = _fetch_yfinance_metric("🇺🇸 미 국채 10년물 (Yahoo ^TNX 보완)", "^TNX")
            lines.append(tnx_line)
    else:
        # Yahoo Finance 폴백 (^TNX 10년물 & ^IRX 3개월물)
        rate_stats: Dict[str, Dict[str, object]] = {}
        for label, ticker in [("🇺🇸 미 국채 10년물", "^TNX"), ("🇺🇸 미 국채 3개월물", "^IRX")]:
            line, stats = _fetch_yfinance_metric(label, ticker)
            lines.append(line)
            if stats is not None:
                rate_stats[ticker] = stats

        if "^TNX" in rate_stats and "^IRX" in rate_stats:
            tnx_curr = rate_stats["^TNX"].get("current")
            tnx_prev = rate_stats["^TNX"].get("previous")
            irx_curr = rate_stats["^IRX"].get("current")
            irx_prev = rate_stats["^IRX"].get("previous")
            if (
                isinstance(tnx_curr, (int, float))
                and isinstance(tnx_prev, (int, float))
                and isinstance(irx_curr, (int, float))
                and isinstance(irx_prev, (int, float))
            ):
                spread_line = format_yield_spread(
                    float(tnx_curr),
                    float(tnx_prev),
                    float(irx_curr),
                    float(irx_prev),
                    label="10Y-3M 금리차",
                )
                if spread_line:
                    lines.append(spread_line)

    for label, ticker in extra_tickers or []:
        line, _ = _fetch_yfinance_metric(label, ticker)
        lines.append(line)

    return lines


def get_market_data() -> str:
    """yfinance(1Y 시계열)와 미 재무부 수익률곡선으로 그룹별 매크로 지표 및 크로스-애셋 비율을 수집합니다."""
    if yf is None:
        return "⚠️ yfinance 라이브러리가 설치되어 있지 않습니다. (pip install yfinance)"

    now_kst_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    sections: List[str] = [
        f"⏱️ 수집 기준: {now_kst_str} (증시·국채·크레딧=정규장 마감, 외환·선물·BTC=실시간)"
    ]
    stats_by_ticker: Dict[str, Optional[Dict[str, object]]] = {}

    for group_title, tickers in MARKET_GROUPS:
        if group_title == "[금리 & 변동성]":
            sections.append("\n".join(_build_rates_section(tickers)))
            continue

        lines: List[str] = [group_title]
        for name, ticker in tickers:
            line, stats = _fetch_yfinance_metric(name, ticker)
            lines.append(line)
            stats_by_ticker[ticker] = stats

        if group_title == "[증시 & 시장폭]":
            breadth_line = _format_ratio_signal(
                "시장폭 (RSP/S&P500 상대강도)",
                stats_by_ticker.get("RSP"),
                stats_by_ticker.get("^GSPC"),
                pos_tag="동일가중 확산",
                neg_tag="대형주 쏠림",
            )
            if breadth_line:
                lines.append(breadth_line)
        elif group_title == "[크레딧 (신용 리스크)]":
            credit_line = _format_ratio_signal(
                "크레딧 (HYG/LQD 상대강도)",
                stats_by_ticker.get("HYG"),
                stats_by_ticker.get("LQD"),
                pos_tag="위험선호·스프레드 축소",
                neg_tag="안전선호·신용경계",
            )
            if credit_line:
                lines.append(credit_line)
            hy_oas = get_fred_series("BAMLH0A0HYM2", limit=30)
            if hy_oas and len(hy_oas) >= 2:
                oas_dt, oas_curr = hy_oas[-1]
                _, oas_prev = hy_oas[-2]
                oas_5d = hy_oas[-6][1] if len(hy_oas) >= 6 else None
                oas_20d = hy_oas[-21][1] if len(hy_oas) >= 21 else None
                lines.append(
                    format_market_metric(
                        "📐 미 하이일드 스프레드 (HY OAS)",
                        "HY_OAS",
                        oas_curr,
                        oas_prev,
                        oas_5d,
                        f"{oas_dt.strftime('%m/%d')} FRED",
                        prev_20d=oas_20d,
                    )
                )
        elif group_title == "[원자재 & 위험자산]":
            cu_au_line = _format_ratio_signal(
                "구리/금 비율 (HG/GC)",
                stats_by_ticker.get("HG=F"),
                stats_by_ticker.get("GC=F"),
                pos_tag="경기민감 우위",
                neg_tag="안전자산 우위",
            )
            if cu_au_line:
                lines.append(cu_au_line)

        sections.append("\n".join(lines))

    return "\n\n".join(sections)


def clean_html_text(raw_text: str) -> str:
    """이중 이스케이프된 HTML 태그(&lt;p&gt; 등)와 엔티티를 제거하고 연속 공백을 정리합니다."""
    unescaped_first = html.unescape(raw_text or "")
    no_tags = re.sub(r"<[^>]+>", " ", unescaped_first)
    unescaped_final = html.unescape(no_tags)
    return re.sub(r"\s+", " ", unescaped_final).strip()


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


def _truncate_summary(summary: str, limit: int = 450) -> str:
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


_NEWS_NOISE_KEYWORDS: Tuple[str, ...] = (
    "[게시판]",
    "[인사]",
    "[부고]",
    "[동정]",
    "[알림]",
    "투자클래스",
    "고객 초청",
    "세미나 개최",
    "이벤트 개최",
    "경제교육대상",
    "교육용 화폐",
    "추징",
    "지방세",
    "장학금",
    "봉사활동",
    "경품",
    "프로모션",
    "co-founder",
    "fires co-founder",
    "advice for most",
)

_MACRO_HIGH_KEYWORDS: Tuple[str, ...] = (
    "연준",
    "fed",
    "fomc",
    "파월",
    "powell",
    "warsh",
    "한은",
    "한국은행",
    "금통위",
    "기준금리",
    "국채",
    "treasury",
    "yield",
    "cpi",
    "pce",
    "인플레",
    "inflation",
    "고용",
    "payrolls",
    "jobs report",
    "unemployment",
    "실업률",
    "gdp",
    "pmi",
    "ism",
    "관세",
    "tariff",
    "ecb",
    "boj",
    "환율",
    "달러",
    "엔화",
    "위안",
    "긴축",
    "tightening",
)

_MACRO_MEDIUM_KEYWORDS: Tuple[str, ...] = (
    "코스피",
    "나스닥",
    "s&p",
    "증시",
    "반도체",
    "칩 규제",
    "ai capex",
    "유가",
    "oil",
    "opec",
    "금값",
    "gold",
    "구리",
    "bitcoin",
    "비트코인",
    "크레딧",
    "스프레드",
    "외국인",
    "수급",
    "실적",
    "earnings",
    "유동성",
    "경기",
    "침체",
    "recession",
    "수출",
    "무역",
    "금리",
)


def _is_noise_news(title: str, summary: str = "") -> bool:
    """게시판·행사·지자체 단신·비매크로 가십성 기사를 필터링합니다."""
    blob = f"{title} {summary}".lower()
    return any(kw in blob for kw in _NEWS_NOISE_KEYWORDS)


def _score_macro_relevance(title: str, summary: str = "") -> int:
    """매크로·통화정책·시장 핵심 키워드 기반으로 기사 관련성 점수를 계산합니다."""
    blob = f"{title} {summary}".lower()
    score = 0
    for kw in _MACRO_HIGH_KEYWORDS:
        if kw in blob:
            score += 2
    for kw in _MACRO_MEDIUM_KEYWORDS:
        if kw in blob:
            score += 1
    return score


def get_naver_news(
    display: int = 10,
    cutoff: Optional[datetime] = None,
    seen_keys: Optional[Set[str]] = None,
) -> List[str]:
    """네이버 뉴스 검색 API가 설정된 경우 노이즈 제거 및 매크로 관련성 정렬 후 핵심 기사를 수집합니다."""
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

        candidates: List[Tuple[int, float, Optional[datetime], str, str, str]] = []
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
            if _is_noise_news(title, desc):
                continue
            score = _score_macro_relevance(title, desc)
            ts = pub_dt.timestamp() if pub_dt else 0.0
            candidates.append(
                (score, ts, pub_dt, "네이버 뉴스", title, _truncate_summary(desc) if desc else "")
            )

        candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)

        results: List[str] = []
        for _, _, pub_dt, src, title, summary in candidates:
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
    """각 RSS 피드별로 최신(cutoff 이내) 경제 헤드라인을 노이즈 필터·매크로 스코어링 후 수집합니다."""
    per_feed_lists: List[List[str]] = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    for source_name, feed_url, max_items, is_google_news, strict_cutoff in RSS_FEEDS:
        feed_entries: List[str] = []
        try:
            resp = requests.get(feed_url, headers=headers, timeout=10)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)

            fresh: List[Tuple[int, datetime, str, str]] = []
            older: List[Tuple[int, Optional[datetime], str, str]] = []

            for item in root.findall(".//item")[:25]:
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

                if not strict_cutoff and _is_noise_news(title, summary):
                    continue

                score = 100 if strict_cutoff else _score_macro_relevance(title, summary)
                if pub_dt is not None and pub_dt >= cutoff:
                    fresh.append((score, pub_dt, title, summary))
                else:
                    older.append((score, pub_dt, title, summary))

            fresh.sort(key=lambda row: (row[0], row[1].timestamp()), reverse=True)
            selected: List[Tuple[Optional[datetime], str, str]] = [
                (pub_dt, title, summary) for _, pub_dt, title, summary in fresh[:max_items]
            ]
            if not selected and not strict_cutoff:
                older.sort(
                    key=lambda row: (
                        row[0],
                        row[1].timestamp() if row[1] is not None else 0.0,
                    ),
                    reverse=True,
                )
                selected = [
                    (pub_dt, title, summary)
                    for _, pub_dt, title, summary in older[: min(2, max_items)]
                ]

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


def get_economic_calendar(mode: str = "daily") -> str:
    """공개 경제 캘린더 피드에서 최근 경과 및 향후 주요 거시 지표 일정(KST)을 수집합니다."""
    major_countries = {"USD", "EUR", "JPY", "CNY", "GBP", "KRW", "All"}
    impact_rank = {"High": 0, "Medium": 1}
    weekdays = ["월", "화", "수", "목", "금", "토", "일"]

    try:
        resp = requests.get(
            ECONOMIC_CALENDAR_URL,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=10,
        )
        resp.raise_for_status()
        events = resp.json()
        if not isinstance(events, list):
            return ""
    except Exception as exc:
        print(f"ℹ️ 경제 캘린더 조회 참고: {exc}")
        return ""

    now_utc = datetime.now(timezone.utc)
    past_window = now_utc - timedelta(hours=72 if mode == "weekly" else 24)
    future_window = now_utc + timedelta(days=7 if mode == "weekly" else 2)

    recent_events: List[Tuple[int, datetime, str]] = []
    upcoming_events: List[Tuple[int, datetime, str]] = []

    for ev in events:
        if not isinstance(ev, dict):
            continue
        impact = str(ev.get("impact") or "").strip()
        country = str(ev.get("country") or "").strip()
        title = str(ev.get("title") or "").strip()
        raw_date = str(ev.get("date") or "").strip()
        if impact not in impact_rank or country not in major_countries or not title or not raw_date:
            continue

        try:
            ev_dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
            if ev_dt.tzinfo is None:
                ev_dt = ev_dt.replace(tzinfo=timezone.utc)
            ev_utc = ev_dt.astimezone(timezone.utc)
        except ValueError:
            continue

        ev_kst = ev_utc.astimezone(KST)
        ts_label = f"{ev_kst.strftime('%m/%d')}({weekdays[ev_kst.weekday()]}) {ev_kst.strftime('%H:%M')} KST"
        badge = "🔴" if impact == "High" else "🟠"
        forecast = str(ev.get("forecast") or "").strip()
        previous = str(ev.get("previous") or "").strip()

        detail_parts: List[str] = []
        if forecast:
            detail_parts.append(f"예상 {forecast}")
        if previous:
            detail_parts.append(f"이전 {previous}")
        detail_str = f" ({' / '.join(detail_parts)})" if detail_parts else ""

        line = f"- {badge} [{ts_label} | {country}] {title}{detail_str}"
        rank = impact_rank[impact]

        if past_window <= ev_utc <= now_utc:
            recent_events.append((rank, ev_utc, line))
        elif now_utc < ev_utc <= future_window:
            upcoming_events.append((rank, ev_utc, line))

    # 중요도(High 우선) 후 시간순 정렬
    recent_events.sort(key=lambda row: (row[0], -row[1].timestamp()))
    upcoming_events.sort(key=lambda row: (row[0], row[1].timestamp()))

    # 선택 후에는 시간순으로 보기 좋게 재정렬
    selected_recent = sorted(recent_events[:6], key=lambda row: row[1])
    selected_upcoming = sorted(upcoming_events[:8], key=lambda row: row[1])

    blocks: List[str] = []
    if selected_recent:
        blocks.append(
            "[최근 경과 주요 지표 (예상/이전)]\n" + "\n".join(row[2] for row in selected_recent)
        )
    if selected_upcoming:
        horizon_label = "이번 주" if mode == "weekly" else "향후 48시간"
        blocks.append(
            f"[{horizon_label} 예정 주요 일정 (KST)]\n"
            + "\n".join(row[2] for row in selected_upcoming)
        )

    return "\n\n".join(blocks)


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
    calendar_summary: str = "",
    previous_report_context: str = "",
) -> str:
    """국내외 IB 매크로 전략가 관점의 텔레그램 HTML 전용 리서치 노트 프롬프트를 생성합니다."""
    calendar_block = (
        f"\n[경제 캘린더 (주요 거시 일정 · KST)]\n{calendar_summary}\n"
        if calendar_summary
        else ""
    )
    continuity_label = (
        "지난 주간 리포트 흐름 (5일치 아카이브)"
        if mode == "weekly"
        else "전일 리포트 요약 (View Continuity)"
    )
    continuity_block = (
        f"\n[{continuity_label}]\n{previous_report_context}\n"
        if previous_report_context
        else ""
    )
    if previous_report_context:
        if mode == "weekly":
            continuity_rule = (
                "\n6. 주간 내러티브 복기(Weekly View Evolution): 위 [지난 주간 리포트 흐름]과 주간 지표를 대조해, "
                "섹션 1 안에 '🔄 주간 뷰 전개' 1~2줄로 지난 일주일간 시장의 핵심 내러티브와 가설이 어떻게 변화했는지 짚어주세요."
            )
        else:
            continuity_rule = (
                "\n6. 전일 뷰 연속성(View Delta): 위 [전일 리포트 요약]과 오늘 지표·뉴스를 대조해, "
                "섹션 1 안에 '🔄 전일 뷰 대비 변화' 1줄로 어제 가설/트리거가 강화되었는지 또는 수정이 필요한지 명시하세요."
            )
    else:
        continuity_rule = ""

    common_rules = f"""당신은 글로벌 투자은행(IB) 매크로 리서치 데스크의 수석 전략가입니다.
단순 뉴스 나열이나 교과서적 기초 설명을 배제하고, 자산군 간 크로스-애셋 인과관계·레짐 변화·수치 기반 트리거와 한국 시장 전이 경로를 압축적으로 제시하는 기관 수준의 모닝 전략 노트를 작성하세요. (특정 개별 종목 매수·매도 리딩은 금지하며, 자산군·스타일·리스크 관리 관점의 의사결정 근거를 제공합니다.)

[작성 기준일]
{date_str}

[수집된 마켓 지표]
{market_summary}
{calendar_block}{continuity_block}
[수집된 핵심 뉴스 및 1차 정책 소스]
{news_summary}

[엄격한 작성 원칙]
1. 환각 금지: 반드시 위 [수집된 마켓 지표], [경제 캘린더], [수집된 핵심 뉴스]에 존재하는 수치·일정·사건만 근거로 작성하세요. 입력에 없는 발표일, 컨센서스 수치, 기업 실적을 지어내지 마세요.
2. 기준 시점·시차 엄수: 각 지표 끝 라벨([MM/DD 종가], [KST MM/DD HH:MM 실시간], [MM/DD 마감·미갱신(직전일)] 등)을 반드시 확인해 정규장 확정 종가와 24시간 실시간 시세, 미 재무부 금리 미갱신 시 Yahoo ^TNX 보완 수치를 혼동하지 마세요. 특히 한국장(전일 15:30)과 밤사이 미국장·EWY 차이를 구분해 해석하세요.
3. 다층 시계열·실질금리 분해·내부 폭 해석: 1D 단기 등락뿐 아니라 5D·1M 추세, 200일 이동평균선(200MA) 괴리, 52주 고점 대비 낙폭(52W고), VIX/MOVE 1Y 백분위, 10년 실질금리(TIPS) vs 기대인플레이션(BEI) 분해, 시장폭(RSP/S&amp;P500), 크레딧(HYG/LQD 및 HY OAS), 구리/금 비율(HG/GC), 10Y-2Y 금리차를 결합해 추세와 단기 노이즈·괴리(Divergence)를 분리하세요.
4. 텔레그램 HTML 전용 출력:
   - 오직 <b>, <i>, <code>, <tg-spoiler> 태그만 사용하세요.
   - 마크다운 문법(**, ##, *, _, `)은 절대 사용하지 마세요.
   - 본문 내 특수기호 &, <, > 는 HTML 태그를 제외하고 &amp;, &lt;, &gt; 로 쓰거나 한글·화살표(→, ↔, ·, vs)로 대체하세요.
5. IB 리서치 문체: 불필요한 미사여구나 초보자용 용어 풀이를 생략하고, 모든 주장 옆에 실제 근거 수치를 괄호로 병기해 정보 밀도를 극대화하세요.{continuity_rule}"""

    if mode == "weekly":
        structure = """
아래 4단계 IB 주간 매크로 전략 노트 구조로 작성하세요. 각 섹션 제목은 <b>...</b>로 감싸세요.

<b>1. ⚡ 주간 매크로 레짐 &amp; 핵심 요약</b>
- 지난주(5D)·월간(1M)·200MA 추세를 근거로 현재 시장 레짐(예: 리플레이션/스태그플레이션 경계/골디락스/위험회피 등)을 판정하고 글로벌 증시 · 금리/크레딧 · 국내 함의를 3줄로 압축하세요.

<b>2. 📊 크로스-애셋 · 시장폭 · 크레딧 정밀 진단</b>
- 주식 내부 폭(S&amp;P 500 vs RSP·IWM, 섹터 로테이션 XLK·XLF·XLE·XLU), 채권/변동성(10Y·2Y·10Y-2Y 금리차·TIP·MOVE), 크레딧(HYG/LQD 상대강도), 외환(DXY·원/달러·엔화·위안화), 원자재(WTI·구리/금 비율·BTC)의 연결고리와 이례적 괴리(Divergence)를 해설하세요.
- 시장 컨센서스와 반대 방향으로 가격이 재조정될 핵심 리스크 요인 1가지를 짚어주세요.

<b>3. 🗓️ 이번 주 정책 · 거시 핵심 변수</b>
- 수집된 연준·한국은행 1차 소스와 글로벌/국내 뉴스에서 확인된 정책 기조·물가·경기·지정학 핵심 변수 3가지를 정리하세요. (입력에 없는 미확인 발표 일자는 추측 금지)

<b>4. 🎯 주간 시나리오 트리거 &amp; 포지셔닝 체크</b>
- 이번 주 뷰를 강화하거나 무효화할 핵심 가격/금리 트리거(Base vs Risk Case)와 자산배분(주식 베타·듀레이션·달러/원 헤지·스타일) 시사점을 제시하세요.
- 핵심 실전 체크리스트 2~3가지를 <tg-spoiler>...</tg-spoiler> 태그로 감싸 배치하세요."""
    else:
        structure = """
아래 5단계 IB 모닝 전략 노트 구조로 작성하세요. 각 섹션 제목은 <b>...</b>로 감싸세요.

<b>1. ⚡ Executive Summary &amp; 매크로 레짐 진단</b>
- 현재 시장을 지배하는 매크로 레짐(성장/물가/유동성·Risk-On/Off)을 1줄로 규정하고, 글로벌 증시·금리/크레딧·한국장 시사점을 각각 1줄씩 압축하세요.

<b>2. 🔀 크로스-애셋 인과관계 &amp; 괴리(Divergence) 점검</b>
- [증시/시장폭(S&amp;P 500·RSP·IWM·SOX·섹터)] ↔ [금리/변동성(10Y·2Y·10Y-2Y·TIP·VIX·MOVE)] ↔ [크레딧(HYG/LQD)] ↔ [FX/원자재(DXY·JPY·CNY·WTI·구리/금·BTC)] 간의 1차·2차 인과 사슬을 3~4개 포인트로 해부하세요.
- 자산군 간 엇박자(예: 주가 상승 vs HYG/LQD 약세 또는 VIX/MOVE 상승, 기술주 vs 동일가중/유틸리티 괴리 등)가 있다면 최우선으로 포착해 의미를 해석하세요.

<b>3. 🎯 시나리오 &amp; 핵심 트리거 (Base vs Risk Case)</b>
- Base Case와 대안 Risk Case를 구분하고, 어떤 수치 레벨/방향(예: 미 10년물, DXY, VIX, HYG/LQD)이 깨질 때 뷰를 수정해야 하는지 무효화 조건과 자산배분(듀레이션·주식 베타·달러 노출) 함의를 제시하세요.

<b>4. 🇰🇷 한국 시장 전이 경로 &amp; 수급 체크</b>
- 밤사이 <code>EWY</code> + <code>SOX</code> + <code>KRW=X</code>(실시간) + <code>JPY/CNY</code> + 미 10년물 조합이 오늘 코스피 시초가·외국인 현/선물 수급·업종 스타일(수출 대형주 vs 금리민감/내수·방어주)에 미치는 영향을 전이 경로별로 분석하세요.

<b>5. 📰 핵심 뉴스 · 정책 시그널 &amp; 금일 체크리스트</b>
- 수집된 1차 정책(연준/한은) 및 글로벌·국내 핵심 뉴스 3~5건을 선별해 "팩트 요약 → 매크로/포지셔닝 함의" 2줄로 압축하세요.
- 맨 아래에는 오늘 장중/야간 최우선 관찰 포인트 2~3가지를 <tg-spoiler>...</tg-spoiler> 태그로 감싸 배치하세요."""

    return f"{common_rules}\n{structure}\n"


def _score_gemini_model(model_name: str) -> Tuple[int, Tuple[int, ...], int, str]:
    """발견된 Gemini 모델을 우선순위(Pro > Flash > Lite, 최신 안정판 우선)로 정렬하기 위한 키를 반환합니다."""
    lower = model_name.lower()
    if lower == "gemini-pro-latest" or ("pro" in lower and "lite" not in lower):
        tier = 0
    elif lower == "gemini-flash-latest" or ("flash" in lower and "lite" not in lower):
        tier = 1
    elif lower == "gemini-flash-lite-latest" or "lite" in lower:
        tier = 2
    else:
        tier = 3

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
                response = requests.post(url, headers=headers, json=payload, timeout=120)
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


def _extract_report_excerpt(report_text: str, limit: int) -> str:
    """저장된 리포트 전문에서 AI 분석 본문('1. ⚡' 이후)을 지정 길이로 발췌합니다."""
    body_start = report_text.find("1. ⚡")
    excerpt = report_text[body_start:] if body_start != -1 else report_text
    if len(excerpt) > limit:
        return excerpt[: limit - 3].rstrip() + "..."
    return excerpt


def fetch_previous_report_from_worker(current_date_str: str, mode: str = "daily") -> str:
    """
    Cloudflare Worker에서 직전 리포트(daily: /latest-report, weekly: /recent-reports?days=7)를 조회해
    뷰 연속성(View Continuity) 컨텍스트를 반환합니다.
    """
    if not WORKER_SYNC_URL or not REPORT_SYNC_SECRET:
        return ""

    base_url = re.sub(r"/sync-report/?$", "", WORKER_SYNC_URL.rstrip("/"))
    headers = {"X-Report-Sync-Secret": REPORT_SYNC_SECRET}

    if mode == "weekly":
        recent_url = f"{base_url}/recent-reports?days=7"
        try:
            resp = requests.get(recent_url, headers=headers, timeout=10)
            if resp.status_code == 200:
                data = resp.json()
                reports = data.get("reports") if isinstance(data, dict) else None
                if isinstance(reports, list):
                    entries: List[str] = []
                    for item in reports:
                        if not isinstance(item, dict):
                            continue
                        item_date = str(item.get("date") or "").strip()
                        item_text = str(item.get("report") or "").strip()
                        if not item_text or item_date == current_date_str:
                            continue
                        entries.append(
                            f"[{item_date}]\n{_extract_report_excerpt(item_text, 420)}"
                        )
                        if len(entries) >= 5:
                            break
                    if entries:
                        print(f"✅ Worker에서 지난 주간 아카이브 {len(entries)}일치 로드 완료!")
                        return "\n\n".join(entries)
        except Exception as exc:
            print(f"ℹ️ Worker 주간 아카이브 조회 참고: {exc}")

    latest_url = f"{base_url}/latest-report"
    try:
        resp = requests.get(latest_url, headers=headers, timeout=10)
        if resp.status_code != 200:
            print(f"ℹ️ Worker 직전 리포트 조회 생략 (HTTP {resp.status_code})")
            return ""
        data = resp.json()
        prev = data.get("report") if isinstance(data, dict) else None
        if not isinstance(prev, dict):
            return ""
        prev_date = str(prev.get("date") or "").strip()
        prev_text = str(prev.get("report") or "").strip()
        if not prev_text or prev_date == current_date_str:
            return ""

        excerpt = _extract_report_excerpt(prev_text, 1200)
        print(f"✅ Worker에서 직전 리포트({prev_date}) 컨텍스트 로드 완료!")
        return f"직전 리포트 기준일: {prev_date}\n{excerpt}"
    except Exception as exc:
        print(f"ℹ️ Worker 직전 리포트 조회 참고: {exc}")
        return ""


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


def _build_compact_market_summary(market_summary: str) -> str:
    """텔레그램 모바일 가독성을 위해 핵심 헤드라인 지표·파생 시그널 위주로 압축합니다. (이메일은 전체 24종 표기)"""
    keep_keywords = (
        "⏱️ 수집 기준:",
        "🇺🇸 S&P 500:",
        "💻 나스닥:",
        "🔌 필라델피아 반도체:",
        "🇰🇷 코스피:",
        "🇰🇷 MSCI 한국 ETF:",
        "📐 시장폭",
        "🇺🇸 미 국채 10년물",
        "🇺🇸 미 국채 2년물",
        "📐 10Y-2Y",
        "📐 10Y-3M",
        "🇺🇸 미 국채 10년 실질금리",
        "🔥 10년 기대인플레이션",
        "📊 주식 변동성 (VIX):",
        "📉 채권 변동성 (MOVE):",
        "📐 크레딧 (HYG/LQD",
        "📐 미 하이일드 스프레드",
        "💵 달러 인덱스 (DXY):",
        "🇰🇷 원/달러 환율:",
        "🛢️ WTI 국제유가:",
        "🥇 금 선물:",
        "₿ 비트코인 (BTC):",
        "📐 구리/금 비율",
    )
    compact_blocks: List[str] = []
    for block in market_summary.split("\n\n"):
        lines = block.splitlines()
        if not lines:
            continue
        if lines[0].startswith("⏱️ 수집 기준:"):
            compact_blocks.append(lines[0])
            continue
        header = lines[0]
        kept = [ln for ln in lines[1:] if any(kw in ln for kw in keep_keywords)]
        if kept:
            compact_blocks.append("\n".join([header] + kept))
    return "\n\n".join(compact_blocks) if compact_blocks else market_summary


def build_email_html(
    date_str: str,
    mode: str,
    market_summary: str,
    ai_body_html: str,
    calendar_summary: str = "",
) -> str:
    """전체 매크로 지표·경제 캘린더·IB 분석 본문을 담은 모바일/PC 호환 풀 HTML 뉴스레터를 생성합니다."""
    if mode == "weekly":
        title = f"{html.escape(date_str)} 주간 매크로 리뷰 &amp; 이번 주 투자 전략"
        badge = "WEEKLY IB MACRO NOTE"
    else:
        title = f"{html.escape(date_str)} 모닝 매크로 &amp; IB 전략 브리핑"
        badge = "DAILY IB MORNING NOTE"

    escaped_market = html.escape(market_summary, quote=False)
    calendar_card_html = ""
    if calendar_summary.strip():
        escaped_cal = html.escape(calendar_summary.strip(), quote=False)
        calendar_card_html = (
            '\n      <div style="background-color:#fffbeb;border:1px solid #fde68a;border-radius:8px;'
            'padding:14px 16px;margin-bottom:20px;">'
            '\n        <div style="font-size:13px;font-weight:700;color:#92400e;margin-bottom:8px;">🗓️ 주요 경제 캘린더 (KST)</div>'
            f'\n        <div style="white-space:pre-line;font-size:13px;line-height:1.65;color:#78350f;">{escaped_cal}</div>'
            "\n      </div>"
        )

    body_html = ai_body_html
    body_html = re.sub(
        r"<tg-spoiler>(.*?)</tg-spoiler>",
        (
            '<div style="margin:12px 0;padding:12px 14px;background-color:#f0f4ff;'
            'border-left:4px solid #3b66f5;border-radius:6px;color:#1e293b;">'
            '<strong style="color:#1e3a8a;">💡 핵심 체크리스트</strong><br>'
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
  <div style="max-width:720px;margin:20px auto;background-color:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
    <div style="background-color:#111827;color:#ffffff;padding:20px 24px;">
      <div style="font-size:11px;letter-spacing:1.2px;color:#93c5fd;font-weight:700;">{badge}</div>
      <h1 style="margin:6px 0 0;font-size:20px;line-height:1.4;color:#ffffff;">📅 {title}</h1>
    </div>
    <div style="padding:20px 24px;">
      <div style="background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:14px 16px;margin-bottom:20px;">
        <div style="font-size:13px;font-weight:700;color:#0f172a;margin-bottom:8px;">📊 전체 매크로 지표 대시보드 (1D · 5D · 1M · 200MA · 52W)</div>
        <div style="white-space:pre-line;font-size:12.5px;line-height:1.65;color:#334155;font-family:Consolas,'Malgun Gothic',monospace;">{escaped_market}</div>
      </div>{calendar_card_html}
      <div style="font-size:15px;line-height:1.75;color:#1f2937;">
        {body_html}
      </div>
    </div>
    <div style="padding:14px 24px;background-color:#f9fafb;border-top:1px solid #e5e7eb;font-size:12px;color:#6b7280;">
      이메일은 전체 지표·경제 캘린더가 포함된 풀 리포트이며, 텔레그램에는 핵심 요약본이 발송되었습니다. 후속 질문은 텔레그램 채팅방에서 바로 이어가실 수 있습니다.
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
    calendar_summary: str = "",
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
        f"[주간 IB 매크로 리뷰 & 투자 전략] {date_str}"
        if mode == "weekly"
        else f"[모닝 IB 매크로 & 전략 브리핑] {date_str}"
    )
    email_html = build_email_html(
        date_str, mode, market_summary, ai_body_html, calendar_summary=calendar_summary
    )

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
            "⏱️ 수집 기준: 2026-11-22 07:12 KST (증시·국채·크레딧=정규장 마감, 외환·선물·BTC=실시간)",
            "\n".join(
                [
                    "[증시 & 시장폭]",
                    format_market_metric("🇺🇸 S&P 500", "^GSPC", 6910.39, 6865.20, 6820.10, "11/21 종가", prev_20d=6750.0, ma_200=6520.0, high_52w=6940.0),
                    format_market_metric("🇺🇸 S&P500 동일가중", "RSP", 184.20, 183.70, 182.90, "11/21 종가", prev_20d=181.50, ma_200=176.00, high_52w=186.50),
                    format_market_metric("💻 나스닥", "^IXIC", 22617.73, 22480.50, 22310.00, "11/21 종가", prev_20d=22010.0, ma_200=20850.0, high_52w=22800.0),
                    format_market_metric("🧩 러셀 2000 (IWM)", "IWM", 232.40, 231.90, 230.10, "11/21 종가", prev_20d=227.50, ma_200=219.00, high_52w=238.00),
                    format_market_metric("🔌 필라델피아 반도체", "^SOX", 8408.59, 8310.12, 8195.40, "11/21 종가", prev_20d=8050.0, ma_200=7450.0, high_52w=8520.0),
                    format_market_metric("🇰🇷 코스피", "^KS11", 4869.96, 4895.10, 4840.20, "11/20 종가", prev_20d=4790.0, ma_200=4510.0, high_52w=4930.0),
                    format_market_metric("🇰🇷 MSCI 한국 ETF", "EWY", 68.45, 67.80, 66.90, "11/21 종가", prev_20d=65.80, ma_200=63.20, high_52w=69.50),
                    "- 📐 시장폭 (RSP/S&P500 상대강도): 1D -0.38% | 5D -0.60% (대형주 쏠림)",
                ]
            ),
            "\n".join(
                [
                    "[섹터 로테이션 (미국)]",
                    format_market_metric("⚙️ 기술 (XLK)", "XLK", 248.30, 245.90, 242.10, "11/21 종가", prev_20d=238.0, ma_200=224.0, high_52w=250.0),
                    format_market_metric("🏦 금융 (XLF)", "XLF", 49.80, 49.95, 49.40, "11/21 종가", prev_20d=48.60, ma_200=45.90, high_52w=50.50),
                    format_market_metric("⛽ 에너지 (XLE)", "XLE", 91.20, 90.40, 89.10, "11/21 종가", prev_20d=87.80, ma_200=86.40, high_52w=94.00),
                    format_market_metric("🛡️ 유틸리티 (XLU)", "XLU", 78.10, 78.50, 77.90, "11/21 종가", prev_20d=77.20, ma_200=74.80, high_52w=80.20),
                ]
            ),
            "\n".join(
                [
                    "[금리 & 변동성]",
                    format_market_metric("🇺🇸 미 국채 10년물", "US10Y", 4.92, 5.04, 5.15, "11/20 마감·미갱신(직전일)", prev_20d=4.85),
                    format_market_metric("🇺🇸 미 국채 2년물", "US2Y", 4.63, 4.76, 4.82, "11/20 마감·미갱신(직전일)", prev_20d=4.68),
                    format_yield_spread(4.92, 5.04, 4.63, 4.76, label="10Y-2Y 금리차") or "",
                    format_market_metric("💧 물가연동채 (TIP)", "TIP", 107.80, 107.40, 107.10, "11/21 종가", prev_20d=106.90, ma_200=106.10, high_52w=108.90),
                    format_market_metric("📊 주식 변동성 (VIX)", "^VIX", 35.89, 33.40, 29.80, "11/21 종가", prev_20d=21.50, pct_rank_1y=94.0),
                    format_market_metric("📉 채권 변동성 (MOVE)", "^MOVE", 118.40, 114.20, 109.50, "11/21 종가", prev_20d=102.0, pct_rank_1y=82.0),
                ]
            ),
            "\n".join(
                [
                    "[크레딧 (신용 리스크)]",
                    format_market_metric("⚠️ 하이일드 채권 (HYG)", "HYG", 78.90, 79.15, 79.40, "11/21 종가", prev_20d=79.60, ma_200=78.40, high_52w=80.20),
                    format_market_metric("🏛️ 투자등급 채권 (LQD)", "LQD", 108.20, 108.10, 107.90, "11/21 종가", prev_20d=107.80, ma_200=107.50, high_52w=110.40),
                    "- 📐 크레딧 (HYG/LQD 상대강도): 1D -0.41% | 5D -0.90% (안전선호·신용경계)",
                ]
            ),
            "\n".join(
                [
                    "[외환]",
                    format_market_metric("💵 달러 인덱스 (DXY)", "DX-Y.NYB", 103.81, 103.42, 102.95, "KST 11/22 07:12 실시간", prev_20d=102.10, ma_200=103.20, high_52w=106.50),
                    format_market_metric("🇰🇷 원/달러 환율", "KRW=X", 1337.80, 1341.20, 1348.50, "KST 11/22 07:12 실시간", prev_20d=1352.00, ma_200=1345.00, high_52w=1395.00),
                    format_market_metric("🇯🇵 달러/엔 환율", "JPY=X", 153.40, 152.90, 151.80, "KST 11/22 07:12 실시간", prev_20d=150.20, ma_200=149.80, high_52w=158.00),
                    format_market_metric("🇨🇳 달러/위안 (역내)", "CNY=X", 7.21, 7.20, 7.18, "KST 11/22 07:12 실시간", prev_20d=7.16, ma_200=7.19, high_52w=7.28),
                ]
            ),
            "\n".join(
                [
                    "[원자재 & 위험자산]",
                    format_market_metric("🛢️ WTI 국제유가", "CL=F", 83.41, 81.90, 79.80, "KST 11/22 07:12 실시간", prev_20d=76.50, ma_200=75.20, high_52w=86.90),
                    format_market_metric("🥇 금 선물", "GC=F", 3515.40, 3492.00, 3440.10, "KST 11/22 07:12 실시간", prev_20d=3360.0, ma_200=3120.0, high_52w=3520.0),
                    format_market_metric("🔩 구리 선물", "HG=F", 4.42, 4.45, 4.48, "KST 11/22 07:12 실시간", prev_20d=4.52, ma_200=4.35, high_52w=4.78),
                    format_market_metric("₿ 비트코인 (BTC)", "BTC-USD", 60906.0, 61450.0, 63200.0, "KST 11/22 07:12 실시간", prev_20d=65400.0, ma_200=62100.0, high_52w=73500.0),
                    "- 📐 구리/금 비율 (HG/GC): 1D -1.33% | 5D -3.45% (안전자산 우위)",
                ]
            ),
        ]
    )


def _build_sample_report_body(mode: str) -> str:
    """API 키 없이 --dry-run 실행 시 사용할 샘플 IB HTML 본문을 반환합니다."""
    if mode == "weekly":
        return (
            "<b>1. ⚡ 주간 매크로 레짐 &amp; 핵심 요약</b>\n"
            "- 현재 레짐: 변동성 확대 속 방어적 성장주 쏠림(Risk-Off 경계).\n"
            "- 미국 증시는 S&amp;P 500(5D +1.3%)과 SOX(5D +2.6%)가 200MA 위를 지켰으나 VIX(35.89, 1Y 94%백분위) 급등으로 경계감이 확대됐습니다.\n"
            "- 구리/금 비율(-3.45%) 및 HYG/LQD(-0.90%) 동반 하락은 실물 경기·신용 리스크 축소 신호로 해석됩니다.\n\n"
            "<b>2. 📊 크로스-애셋 · 시장폭 · 크레딧 정밀 진단</b>\n"
            "- 시장폭(RSP/S&amp;P500 5D -0.60%)과 러셀2000 부진은 지수 상승이 대형 기술주(XLK)에 편중돼 있음을 시사합니다.\n"
            "- 리스크 요인: 유가(WTI 5D +4.5%) 강세가 장기물 금리 재반등을 자극할 경우 고밸류 기술주 멀티플 압박이 커질 수 있습니다.\n\n"
            "<b>3. 🗓️ 이번 주 정책 · 거시 핵심 변수</b>\n"
            "- 연준·한국은행 1차 정책 메시지 톤, 유가 상단 돌파 여부, 하이일드 스프레드 추가 확대 여부를 주시해야 합니다.\n\n"
            "<b>4. 🎯 주간 시나리오 트리거 &amp; 포지셔닝 체크</b>\n"
            "- Base Case: VIX 30선 안착 전까지 대형 우량주·단기채 중심 방어적 유지 / 무효화 조건: HYG/LQD 반등 및 VIX 25 하회.\n"
            "<tg-spoiler>체크 포인트: 1) HYG/LQD 비율의 5D 플러스 전환 여부 2) WTI 85달러 상향 돌파 시 인플레 헤지 비중 점검 3) EWY 대비 코스피 갭 보정</tg-spoiler>"
        )

    return (
        "<b>1. ⚡ Executive Summary &amp; 매크로 레짐 진단</b>\n"
        "- 매크로 레짐: 빅테크 주도의 제한적 Risk-On 이면에 신용·변동성 경계가 동반된 '과도기적 경계 장세'입니다.\n"
        "- S&amp;P 500(+0.66%)·나스닥(+0.61%)·SOX(+1.19%)가 상승했으나 VIX(35.89, 1Y 94%백분위)와 MOVE(118.40)가 동시에 상승했습니다.\n"
        "- EWY(+0.96%) 강세와 원/달러 안정(1,337.80 실시간)은 전일 코스피(-0.51%) 대비 우호적 출발 여건을 시사합니다.\n\n"
        "<b>2. 🔀 크로스-애셋 인과관계 &amp; 괴리(Divergence) 점검</b>\n"
        "- 핵심 괴리: 주가 지수 상승에도 불구하고 시장폭(RSP/S&amp;P500 -0.38%)과 크레딧(HYG/LQD -0.41%)이 동반 약세로 엇박자를 보였습니다.\n"
        "- 안전자산 선호로 금(+0.67%)과 국채 매수(10Y -12.0bp)가 유입되며 구리/금 비율(-1.33%)도 경기 방어 쪽으로 기울었습니다.\n\n"
        "<b>3. 🎯 시나리오 &amp; 핵심 트리거 (Base vs Risk Case)</b>\n"
        "- Base Case: 대형 기술주·수출주 중심 압축 대응, 듀레이션은 중립 유지.\n"
        "- Risk Case 트리거: MOVE 125 돌파 또는 HYG/LQD 추가 하락(-1% 이상) 시 주식 베타 축소 및 현금/단기채 비중 상향.\n\n"
        "<b>4. 🇰🇷 한국 시장 전이 경로 &amp; 수급 체크</b>\n"
        "- SOX(+1.19%)와 EWY(+0.96%) 강세, 원/달러 1,337원대 하락(원화 강세)은 외국인 현·선물 순매수 유입에 우호적이나 VIX 고점이 상단을 제한할 수 있습니다.\n\n"
        "<b>5. 📰 핵심 뉴스 · 정책 시그널 &amp; 금일 체크리스트</b>\n"
        "- 금융위기 확률 경고 및 기술 인프라 이슈 → 변동성 프리미엄 지속, 크레딧 스프레드 연동 점검 필요.\n"
        "<tg-spoiler>금일 체크리스트: 1) 장 초반 외국인 반도체 현물·선물 동반 순매수 여부 2) 원/달러 1,335원 하향 안착 여부 3) 아시아장 미 국채 금리 선물 흐름</tg-spoiler>"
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
        print("🧪 [Dry-Run 모드] 샘플 데이터로 지표·캘린더·프롬프트·HTML 정제·분할 로직을 검증합니다.")
        market_summary = _build_sample_market_summary()
        calendar_summary = (
            "[향후 48시간 예정 주요 일정 (KST)]\n"
            "- 🔴 [11/22(금) 22:30 KST | USD] Non-Farm Employment Change (예상 86K / 이전 165K)"
        )
        previous_report_context = ""
        news_summary = (
            "[CNBC Economy | 11/22 00:04] Tech outages are fueling a new doomsday economy\n"
            "  - 요약: 기술 인프라 장애 우려가 시장 변동성과 리스크 프리미엄을 자극하고 있습니다.\n\n"
            "[한국경제 금융 | 11/22 18:13] \"금융위기 확률 40%\" 월가서 커지는 경고 목소리"
        )
    else:
        print("1️⃣ 글로벌 및 국내 매크로 마켓 데이터 수집 중...")
        market_summary = get_market_data()
        print("2️⃣ 연준·한은 · CNBC · 연합뉴스 · 한국경제 · Google News 최신 기사 수집 중...")
        news_summary = collect_all_news(mode=resolved_mode)
        print("📅 주요 경제 캘린더(KST) 및 직전 리포트 컨텍스트 확인 중...")
        calendar_summary = get_economic_calendar(mode=resolved_mode)
        previous_report_context = fetch_previous_report_from_worker(date_str, mode=resolved_mode)

    prompt = build_investor_prompt(
        date_str,
        market_summary,
        news_summary,
        mode=resolved_mode,
        calendar_summary=calendar_summary,
        previous_report_context=previous_report_context,
    )

    if fetch_only:
        print("✅ [Fetch-Only 완료] 실제 지표·경제 캘린더·뉴스 수집 결과를 반환합니다.")
        cal_preview = calendar_summary or "(예정된 주요 일정 없음)"
        return (
            f"=== [수집된 마켓 지표] ===\n{market_summary}\n\n"
            f"=== [경제 캘린더] ===\n{cal_preview}\n\n"
            f"=== [수집된 핵심 뉴스] ===\n{news_summary}\n\n"
            f"=== [생성된 프롬프트 길이: {len(prompt)}자] ==="
        )

    telegram_market_summary = _build_compact_market_summary(market_summary)
    telegram_header = _build_report_header(date_str, telegram_market_summary, mode=resolved_mode)
    full_header = _build_report_header(date_str, market_summary, mode=resolved_mode)
    if dry_run and not GEMINI_API_KEY:
        ai_body = _build_sample_report_body(mode=resolved_mode)
    else:
        print("3️⃣ Google Gemini AI 분석 리포트 생성 중...")
        ai_body = generate_ai_report(prompt)

    sanitized_ai_body = sanitize_telegram_html(ai_body)
    telegram_report = sanitize_telegram_html(telegram_header + sanitized_ai_body)
    full_report = sanitize_telegram_html(full_header + sanitized_ai_body)

    if dry_run:
        chunks = split_message(telegram_report, max_length=TELEGRAM_MAX_LENGTH)
        email_html = build_email_html(
            date_str,
            resolved_mode,
            market_summary,
            sanitized_ai_body,
            calendar_summary=calendar_summary,
        )
        print(
            f"✅ [Dry-Run 완료] 텔레그램 요약본: {len(telegram_report)}자 (분할: {len(chunks)}개) | "
            f"이메일 풀 HTML: {len(email_html)}자"
        )
        return telegram_report

    print("4️⃣ 텔레그램 메시지 전송 중...")
    if not send_telegram_message(telegram_report):
        raise RuntimeError(
            "텔레그램 메시지 전송에 실패했습니다. "
            "TELEGRAM_TOKEN, TELEGRAM_CHAT_ID 및 봇과의 대화 시작(/start) 여부를 확인해 주세요."
        )
    print("✅ 텔레그램 AI 투자·매크로 리포트 발송 완료!")
    sync_report_to_worker(date_str, resolved_mode, market_summary, news_summary, full_report)
    send_email_report(
        date_str,
        resolved_mode,
        market_summary,
        sanitized_ai_body,
        _strip_html_tags(full_report),
        calendar_summary=calendar_summary,
    )
    return telegram_report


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
