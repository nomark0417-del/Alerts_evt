#!/usr/bin/env python3
"""오늘(KST) 리포트가 이미 발송됐는지 Cloudflare Worker KV(/latest-report)로 확인합니다.

GitHub `schedule`과 Cloudflare Worker의 `workflow_dispatch`가 같은 날 겹쳐 실행될 때
리포트가 두 번 발송되는 것을 막기 위한 중복 가드입니다.

동작 규칙
- `FORCE_RUN=true`  → 검사 없이 실행 (skip=false)
- `WORKER_SYNC_URL`·`REPORT_SYNC_SECRET` 미설정 → 검사 생략 (skip=false)
- 최신 리포트의 `synced_at`(KST) 날짜가 오늘과 같음 → **skip=true**
- 조회·해석 실패 → **skip=false** (발송 누락이 중복보다 나쁘므로 fail-open)

결과는 표준출력 한 줄(`dedupe_result=...`)과 `GITHUB_OUTPUT`의 `skip=true|false`로 남깁니다.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

KST = dt.timezone(dt.timedelta(hours=9))
LOOKUP_TIMEOUT_SECONDS = 15

KOREAN_DATE_RE = re.compile(r"(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일")


def kst_today(now: Optional[dt.datetime] = None) -> str:
    current = now.astimezone(KST) if now else dt.datetime.now(KST)
    return current.strftime("%Y-%m-%d")


def latest_report_url(worker_sync_url: str) -> str:
    base = re.sub(r"/sync-report/?$", "", (worker_sync_url or "").strip().rstrip("/"))
    return f"{base}/latest-report"


def report_date_kst(report: Dict[str, Any]) -> Optional[str]:
    """동기화 시각(우선) 또는 리포트 날짜 문자열에서 KST 날짜(YYYY-MM-DD)를 뽑습니다."""
    synced_at = str(report.get("synced_at") or "").strip()
    if synced_at:
        try:
            parsed = dt.datetime.fromisoformat(synced_at)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=KST)
            return parsed.astimezone(KST).strftime("%Y-%m-%d")
        except ValueError:
            pass

    raw_date = str(report.get("date") or "")
    match = KOREAN_DATE_RE.search(raw_date)
    if match:
        year, month, day = (int(part) for part in match.groups())
        try:
            return dt.date(year, month, day).isoformat()
        except ValueError:
            return None
    return None


def fetch_latest_report(worker_sync_url: str, secret: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """성공하면 (report dict 또는 None, 사유) 를 돌려줍니다."""
    request = urllib.request.Request(
        latest_report_url(worker_sync_url),
        headers={
            "X-Report-Sync-Secret": secret,
            "Accept": "application/json",
            # Cloudflare는 기본 `Python-urllib/x.y` UA를 error 1010(HTTP 403)으로 차단합니다.
            "User-Agent": "alerts-evt-dedupe/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=LOOKUP_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        return None, f"lookup_http_{exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, f"lookup_failed:{type(exc).__name__}"
    except (ValueError, UnicodeDecodeError):
        return None, "lookup_invalid_json"

    report = payload.get("report") if isinstance(payload, dict) else None
    if not isinstance(report, dict):
        return None, "no_latest_report"
    return report, "ok"


def decide_skip(
    *,
    force: bool,
    worker_sync_url: str,
    secret: str,
    today_kst: str,
    report: Optional[Dict[str, Any]],
    reason: str,
) -> Tuple[bool, str]:
    """(skip, 사유) 반환. 발송을 막는 쪽(skip=True)은 근거가 확실할 때만."""
    if force:
        return False, "force"
    if not worker_sync_url or not secret:
        return False, "no_worker_config"
    if report is None:
        return False, reason
    sent_date = report_date_kst(report)
    if not sent_date:
        return False, "unknown_report_date"
    if sent_date == today_kst:
        return True, f"already_sent:{sent_date}"
    return False, f"last_sent:{sent_date}"


def write_output(skip: bool, reason: str) -> None:
    print(f"dedupe_result={reason} skip={str(skip).lower()}")
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write(f"skip={'true' if skip else 'false'}\n")
            handle.write(f"reason={reason}\n")


def main() -> int:
    force = (os.environ.get("FORCE_RUN") or "false").strip().lower() in {"true", "1", "yes"}
    worker_sync_url = (os.environ.get("WORKER_SYNC_URL") or "").strip()
    secret = (os.environ.get("REPORT_SYNC_SECRET") or "").strip()

    report: Optional[Dict[str, Any]] = None
    reason = "skipped_lookup"
    if not force and worker_sync_url and secret:
        report, reason = fetch_latest_report(worker_sync_url, secret)

    skip, reason = decide_skip(
        force=force,
        worker_sync_url=worker_sync_url,
        secret=secret,
        today_kst=kst_today(),
        report=report,
        reason=reason,
    )
    write_output(skip, reason)
    if skip:
        print("오늘(KST) 리포트가 이미 발송되어 이 실행은 건너뜁니다. (강제 실행: force=true)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
