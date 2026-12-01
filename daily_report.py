"""
종강시계 일일 사용 통계 리포트

GA4 Data API로 어제 데이터를 조회해 Slack Incoming Webhook으로 보낸다.
Vercel Cron(매일 00:00 UTC = 09:00 KST)이 /api/cron/daily-report 를 호출한다.

필요한 환경변수
- GA_PROPERTY_ID          : GA4 속성 ID (숫자)
- GA_SERVICE_ACCOUNT_KEY  : 서비스 계정 JSON 키 전체 (GA 속성에 '뷰어'로 추가돼 있어야 함)
- SLACK_WEBHOOK_URL       : 리포트를 받을 채널의 Incoming Webhook
"""

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import requests
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

GA_DATA_API = "https://analyticsdata.googleapis.com/v1beta/properties/{pid}:runReport"
GA_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
KST = timezone(timedelta(hours=9))

# 리포트에 보여줄 기능 이벤트 (순서 무관 — 사용률 순으로 정렬해서 보여줌)
FEATURE_LABELS: Dict[str, str] = {
    "bookmark_click": "바로가기",
    "subpage_view": "위젯 화면",
    "meal_open": "학식 보기",
    "notice_click": "공지 클릭",
    "library_click": "열람실 예약",
    "random_menu": "랜덤 메뉴",
    "timetable_search_open": "시간표 검색창",
    "timetable_search": "시간표 검색",
    "course_add": "강의 담기",
    "syllabus_open": "강의계획서",
    "bg_change": "배경 변경",
    "setting_open": "설정",
    "dev_notice_open": "개발자 공지",
    "bookmark_add": "바로가기 추가",
    "bookmark_pin": "바로가기 고정",
    "dev_intro_open": "개발자 소개",
    "feedback_submit": "피드백",
}

# 특이사항으로 잡을 최소 사용자 수 (작은 숫자의 큰 변동률은 무시)
ANOMALY_MIN_USERS = 10


class ReportConfigError(Exception):
    pass


# ---------------------------------------------------------------------------
# GA4 Data API
# ---------------------------------------------------------------------------

def _access_token() -> str:
    raw = os.getenv("GA_SERVICE_ACCOUNT_KEY")
    if not raw:
        raise ReportConfigError("GA_SERVICE_ACCOUNT_KEY 없음")
    creds = service_account.Credentials.from_service_account_info(
        json.loads(raw), scopes=[GA_SCOPE]
    )
    creds.refresh(GoogleAuthRequest())
    return creds.token


def _run_report(token: str, body: dict) -> dict:
    pid = os.getenv("GA_PROPERTY_ID")
    if not pid:
        raise ReportConfigError("GA_PROPERTY_ID 없음")
    res = requests.post(
        GA_DATA_API.format(pid=pid.strip()),
        headers={"Authorization": f"Bearer {token}"},
        json=body,
        timeout=15,
    )
    res.raise_for_status()
    return res.json()


def _rows(report: dict) -> List[dict]:
    """runReport 응답을 [{dims: [...], metrics: [...], range: 'date_range_0'}] 로 단순화."""
    dim_headers = [h["name"] for h in report.get("dimensionHeaders", [])]
    out = []
    for row in report.get("rows", []):
        dims = [d.get("value") for d in row.get("dimensionValues", [])]
        metrics = [float(m.get("value") or 0) for m in row.get("metricValues", [])]
        rng = None
        if "dateRange" in dim_headers:
            rng = dims[dim_headers.index("dateRange")]
            dims = [v for i, v in enumerate(dims) if dim_headers[i] != "dateRange"]
        out.append({"dims": dims, "metrics": metrics, "range": rng})
    return out


def _event_filter(name: str) -> dict:
    return {"filter": {"fieldName": "eventName", "stringFilter": {"value": name}}}


def collect(report_date: datetime) -> dict:
    """report_date(KST 날짜) 하루치 지표를 모은다."""
    token = _access_token()
    day = report_date.strftime("%Y-%m-%d")
    prev = (report_date - timedelta(days=1)).strftime("%Y-%m-%d")
    week = (report_date - timedelta(days=7)).strftime("%Y-%m-%d")
    ranges = [
        {"startDate": day, "endDate": day, "name": "day"},
        {"startDate": prev, "endDate": prev, "name": "prev"},
        {"startDate": week, "endDate": week, "name": "week"},
    ]

    # 1) 새 탭을 연 사용자 = 활성 사용자, 새 탭 수
    overview = _rows(_run_report(token, {
        "dateRanges": ranges,
        "metrics": [{"name": "totalUsers"}, {"name": "eventCount"}],
        "dimensionFilter": _event_filter("newtab_open"),
    }))
    by_range = {r["range"]: r["metrics"] for r in overview}

    def users(rng):
        return int(by_range.get(rng, [0, 0])[0])

    active = users("day")
    newtabs = int(by_range.get("day", [0, 0])[1])

    # 2) 이벤트별 사용자 수 (어제 / 지난주 같은 요일)
    events = _rows(_run_report(token, {
        "dateRanges": [ranges[0], ranges[2]],
        "dimensions": [{"name": "eventName"}],
        "metrics": [{"name": "totalUsers"}],
        "limit": 100,
    }))
    event_users: Dict[str, Dict[str, int]] = {}
    for r in events:
        event_users.setdefault(r["dims"][0], {})[r["range"]] = int(r["metrics"][0])

    # 3) 캠퍼스 비율 / 인기 바로가기 — 맞춤 측정기준 미등록이면 건너뜀
    campus = _optional_breakdown(token, ranges[0], "campus", "newtab_open")
    links = _optional_breakdown(token, ranges[0], "link_name", "bookmark_click", limit=5)

    return {
        "date": report_date,
        "active": active,
        "active_prev": users("prev"),
        "active_week": users("week"),
        "newtabs": newtabs,
        "new_installs": event_users.get("campus_select_first", {}).get("day", 0),
        "event_users": event_users,
        "campus": campus,
        "links": links,
    }


def _optional_breakdown(token, date_range, param, event_name, limit=10) -> Optional[List[tuple]]:
    try:
        rows = _rows(_run_report(token, {
            "dateRanges": [date_range],
            "dimensions": [{"name": f"customEvent:{param}"}],
            "metrics": [{"name": "totalUsers"}],
            "dimensionFilter": _event_filter(event_name),
            "orderBys": [{"metric": {"metricName": "totalUsers"}, "desc": True}],
            "limit": limit,
        }))
    except requests.HTTPError:
        return None
    return [
        (r["dims"][0], int(r["metrics"][0]))
        for r in rows
        if r["dims"][0] and r["dims"][0] != "(not set)"
    ]


# ---------------------------------------------------------------------------
# Slack 메시지
# ---------------------------------------------------------------------------

WEEKDAYS = "월화수목금토일"


def _pct_change(cur: int, base: int) -> str:
    if base == 0:
        return "–"
    diff = (cur - base) / base * 100
    return f"{diff:+.0f}%"


def _bar(ratio: float, width: int = 12) -> str:
    filled = round(max(0.0, min(ratio, 1.0)) * width)
    return "▇" * filled + "·" * (width - filled)


def build_message(d: dict) -> dict:
    date = d["date"]
    title = f"📊 종강시계 일일 리포트 — {date.month}/{date.day} ({WEEKDAYS[date.weekday()]})"
    active = d["active"]

    if active == 0:
        return {"text": title, "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": title}},
            {"type": "section", "text": {"type": "mrkdwn",
                "text": "어제 수집된 데이터가 없어요. (새 버전 배포 전이거나 집계 지연일 수 있어요)"}},
        ]}

    per_user = d["newtabs"] / active if active else 0
    summary = (
        f"👥 *활성 사용자* {active:,}명  "
        f"(전날 {_pct_change(active, d['active_prev'])} · 지난주 같은 요일 {_pct_change(active, d['active_week'])})\n"
        f"🆕 *신규 설치* {d['new_installs']:,}명\n"
        f"🗂 *사용자당 새 탭* {per_user:.1f}회"
    )
    if d["campus"]:
        total = sum(n for _, n in d["campus"]) or 1
        names = {"SEOUL": "서울", "GLOBAL": "글로벌"}
        parts = [f"{names.get(k, k)} {n / total * 100:.0f}%" for k, n in d["campus"]]
        summary += "\n🏫 *캠퍼스* " + " · ".join(parts)

    # 기능 사용률
    rates = []
    for ev, label in FEATURE_LABELS.items():
        u = d["event_users"].get(ev, {}).get("day", 0)
        if u:
            rates.append((label, u, u / active))
    rates.sort(key=lambda x: x[2], reverse=True)
    if rates:
        # 한글 폭이 제각각이라 막대·퍼센트를 앞에 두고 이름을 뒤에 붙여 정렬을 맞춘다
        lines = [f"{_bar(r)} {r * 100:4.0f}%  {label} ({u:,}명)" for label, u, r in rates]
        feature_text = "*🔥 기능 사용률* (활성 사용자 대비)\n```" + "\n".join(lines) + "```"
    else:
        feature_text = "*🔥 기능 사용률*\n기능 사용 기록이 없어요."

    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": title}},
        {"type": "section", "text": {"type": "mrkdwn", "text": summary}},
        {"type": "divider"},
        {"type": "section", "text": {"type": "mrkdwn", "text": feature_text}},
    ]

    extras = []
    if d["links"]:
        extras.append("🔗 *인기 바로가기* " + " > ".join(f"{name}({n})" for name, n in d["links"]))

    anomalies = []
    for ev, label in FEATURE_LABELS.items():
        cur = d["event_users"].get(ev, {}).get("day", 0)
        base = d["event_users"].get(ev, {}).get("week", 0)
        if max(cur, base) < ANOMALY_MIN_USERS or base == 0:
            continue
        change = (cur - base) / base
        if change >= 1.0 or change <= -0.5:
            anomalies.append(f"{label} {change * 100:+.0f}%")
    if anomalies:
        extras.append("📌 *지난주 같은 요일 대비 큰 변화* " + ", ".join(anomalies))

    if extras:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(extras)}})

    return {"text": title, "blocks": blocks}


def send_to_slack(message: dict) -> None:
    url = os.getenv("SLACK_WEBHOOK_URL")
    if not url:
        raise ReportConfigError("SLACK_WEBHOOK_URL 없음")
    res = requests.post(url, json=message, timeout=10)
    res.raise_for_status()


def run(report_date: Optional[datetime] = None) -> dict:
    """리포트를 만들어 Slack으로 보낸다. report_date 기본값은 KST 기준 어제."""
    if report_date is None:
        report_date = datetime.now(KST) - timedelta(days=1)
    data = collect(report_date)
    message = build_message(data)
    send_to_slack(message)
    return {"date": report_date.strftime("%Y-%m-%d"), "active": data["active"]}
