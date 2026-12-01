"""
종강시계 일일 사용 통계 리포트

GA4 Data API로 오늘 / 최근 7일 / 최근 30일 / 전체 통계를 조회해 Slack Incoming Webhook으로 보낸다.
Vercel Cron(매일 14:00 UTC = 23:00 KST)이 /api/cron/daily-report 를 호출한다.

필요한 환경변수
- GA_PROPERTY_ID          : GA4 속성 ID (숫자)
- GA_SERVICE_ACCOUNT_KEY  : 서비스 계정 JSON 키 전체 (GA 속성에 '뷰어'로 추가돼 있어야 함)
- SLACK_WEBHOOK_URL       : 리포트를 받을 채널의 Incoming Webhook

참고: GA4는 당일 데이터를 몇 시간 늦게 반영할 수 있어서 '오늘' 숫자는 실제보다 조금 적게 나올 수 있다.
"""

import json
import os
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import requests
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

GA_DATA_API = "https://analyticsdata.googleapis.com/v1beta/properties/{pid}:runReport"
GA_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
KST = timezone(timedelta(hours=9))

# 통계 수집 시작일 (확장 프로그램 2.2.2 공개일) — '전체' 기간의 시작
TRACKING_START = "2026-12-01"

# 기간 이름 (GA dateRange name) → 표 머리글
PERIODS = [("today", "오늘"), ("d7", "7일"), ("d30", "30일"), ("all", "전체")]

# 리포트에 보여줄 기능 이벤트 (사용률 순으로 정렬해서 보여줌)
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
WEEKDAYS = "월화수목금토일"
SPARK = "▁▂▃▄▅▆▇█"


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
    """runReport 응답을 [{dims: [...], metrics: [...], range: 'today'}] 로 단순화."""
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


def _ymd(d: datetime) -> str:
    return d.strftime("%Y-%m-%d")


def collect(today: datetime) -> dict:
    """today(KST) 기준 오늘 / 7일 / 30일 / 전체 지표를 모은다."""
    token = _access_token()
    t = _ymd(today)
    start_all = min(TRACKING_START, t)
    ranges = [
        {"startDate": t, "endDate": t, "name": "today"},
        {"startDate": max(_ymd(today - timedelta(days=6)), start_all), "endDate": t, "name": "d7"},
        {"startDate": max(_ymd(today - timedelta(days=29)), start_all), "endDate": t, "name": "d30"},
        {"startDate": start_all, "endDate": t, "name": "all"},
    ]

    # 통계 초기에는 기간이 겹쳐 같은 날짜 범위가 생기므로, 중복 없이 조회한 뒤 기간 이름으로 되돌린다
    uniq: Dict[tuple, str] = {}
    for r in ranges:
        uniq.setdefault((r["startDate"], r["endDate"]), f"r{len(uniq)}")
    query_ranges = [{"startDate": s, "endDate": e, "name": n} for (s, e), n in uniq.items()]
    period_of = {r["name"]: uniq[(r["startDate"], r["endDate"])] for r in ranges}

    def by_period(raw: Dict[str, object], default):
        return {p: raw.get(q, default) for p, q in period_of.items()}

    # 1) 기간별 이용자(고유) · 새 탭 수 — 새 탭을 연 사용자 = 활성 사용자
    overview = by_period({r["range"]: r["metrics"] for r in _rows(_run_report(token, {
        "dateRanges": query_ranges,
        "metrics": [{"name": "totalUsers"}, {"name": "eventCount"}],
        "dimensionFilter": _event_filter("newtab_open"),
    }))}, [0, 0])
    users = {k: int(overview.get(k, [0, 0])[0]) for k, _ in PERIODS}
    newtabs = {k: int(overview.get(k, [0, 0])[1]) for k, _ in PERIODS}

    # 2) 기간별 이벤트 사용자 수
    raw_events: Dict[str, Dict[str, int]] = {}
    for r in _rows(_run_report(token, {
        "dateRanges": query_ranges,
        "dimensions": [{"name": "eventName"}],
        "metrics": [{"name": "totalUsers"}],
        "limit": 200,
    })):
        raw_events.setdefault(r["dims"][0], {})[r["range"]] = int(r["metrics"][0])
    event_users = {ev: by_period(v, 0) for ev, v in raw_events.items()}

    # 3) 최근 30일 일별 활성 사용자 — 일평균·추이 그래프용
    daily: Dict[str, int] = {}
    for r in _rows(_run_report(token, {
        "dateRanges": [{"startDate": ranges[2]["startDate"], "endDate": t}],
        "dimensions": [{"name": "date"}],
        "metrics": [{"name": "totalUsers"}],
        "dimensionFilter": _event_filter("newtab_open"),
    })):
        daily[r["dims"][0]] = int(r["metrics"][0])  # 'YYYYMMDD'

    # 4) 지난주 같은 요일 (오늘과 비교용)
    week_ago = today - timedelta(days=7)
    week_users: Dict[str, int] = {}
    for r in _rows(_run_report(token, {
        "dateRanges": [{"startDate": _ymd(week_ago), "endDate": _ymd(week_ago)}],
        "dimensions": [{"name": "eventName"}],
        "metrics": [{"name": "totalUsers"}],
        "limit": 100,
    })):
        week_users[r["dims"][0]] = int(r["metrics"][0])

    # 5) 캠퍼스 비율(30일) / 인기 바로가기(7일) — 맞춤 측정기준 미등록이면 건너뜀
    campus = _optional_breakdown(token, ranges[2], "campus", "newtab_open")
    links = _optional_breakdown(token, ranges[1], "link_name", "bookmark_click", limit=5)

    return {
        "date": today,
        "ranges": {r["name"]: (r["startDate"], r["endDate"]) for r in ranges},
        "users": users,
        "newtabs": newtabs,
        "installs": {k: event_users.get("campus_select_first", {}).get(k, 0) for k, _ in PERIODS},
        "event_users": event_users,
        "daily": daily,
        "week_users": week_users,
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

def _days_in(rng) -> int:
    s, e = (datetime.strptime(x, "%Y-%m-%d") for x in rng)
    return (e - s).days + 1


def _pct(n: int, base: int) -> str:
    return f"{n / base * 100:.0f}%" if base else "–"


def _sparkline(values: List[int]) -> str:
    if not values:
        return ""
    # 최솟값~최댓값 사이로 늘려야 작은 변화도 눈에 보인다
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1
    return "".join(SPARK[round((v - lo) / span * (len(SPARK) - 1))] for v in values)


def _display_width(text: str) -> int:
    """고정폭 글꼴에서 한글 등 전각 문자는 2칸을 차지한다."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _table(header: List[str], rows: List[tuple], width: int = 7) -> str:
    """숫자 칸은 오른쪽 정렬, 한글 이름은 맨 뒤에 붙여 고정폭 정렬을 유지한다."""
    lines = ["".join(" " * (width - _display_width(h)) + h for h in header)]
    for cells, label in rows:
        lines.append("".join(str(c).rjust(width) for c in cells) + "   " + label)
    return "```" + "\n".join(lines) + "```"


def build_message(d: dict) -> dict:
    date = d["date"]
    title = f"📊 종강시계 리포트 — {date.month}/{date.day} ({WEEKDAYS[date.weekday()]}) 23시 기준"
    users, newtabs, installs = d["users"], d["newtabs"], d["installs"]
    keys = [k for k, _ in PERIODS]
    heads = [h for _, h in PERIODS]

    if users["all"] == 0:
        return {"text": title, "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": title}},
            {"type": "section", "text": {"type": "mrkdwn",
                "text": "아직 수집된 데이터가 없어요. (사용자 업데이트 전이거나 GA 집계 지연일 수 있어요)"}},
        ]}

    # 일평균 활성 사용자 (기간 내 일별 활성 사용자의 평균)
    def daily_avg(key):
        s, e = d["ranges"][key]
        vals = [v for day, v in d["daily"].items() if s.replace("-", "") <= day <= e.replace("-", "")]
        n = _days_in(d["ranges"][key])
        return round(sum(vals) / n) if key != "all" and n else None

    avg = {k: daily_avg(k) for k in ("d7", "d30")}
    summary_rows = [
        ([f"{users[k]:,}" for k in keys], "이용자 (기간 내 고유)"),
        (["–", f"{avg['d7']:,}", f"{avg['d30']:,}", "–"], "일평균 이용자"),
        ([f"{installs[k]:,}" for k in keys], "신규 설치"),
        ([f"{newtabs[k]:,}" for k in keys], "새 탭 열기"),
        ([f"{newtabs[k] / users[k]:.1f}" if users[k] else "–" for k in keys], "이용자당 새 탭"),
    ]
    summary = "*👥 이용 현황*\n" + _table(heads, summary_rows)

    # 최근 7일 추이
    last7 = []
    for i in range(6, -1, -1):
        day = date - timedelta(days=i)
        if _ymd(day) < TRACKING_START:
            continue
        last7.append((day, d["daily"].get(day.strftime("%Y%m%d"), 0)))
    trend = (
        "*📈 최근 7일 일별 이용자*  "
        + f"`{_sparkline([v for _, v in last7])}`\n"
        + "  ".join(f"{day.month}/{day.day} {v:,}" for day, v in last7)
    )

    # 기능 사용률 (기간 이용자 대비) — 30일 사용률 순
    feature_rows = []
    for ev, label in FEATURE_LABELS.items():
        eu = d["event_users"].get(ev, {})
        if not any(eu.get(k) for k in keys):
            continue
        feature_rows.append(([_pct(eu.get(k, 0), users[k]) for k in keys], label, eu.get("d30", 0) / (users["d30"] or 1)))
    feature_rows.sort(key=lambda x: x[2], reverse=True)
    if feature_rows:
        features = "*🔥 기능 사용률* (각 기간 이용자 중 사용한 비율)\n" + _table(
            heads, [(cells, label) for cells, label, _ in feature_rows]
        )
    else:
        features = "*🔥 기능 사용률*\n기능 사용 기록이 아직 없어요."

    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": title}},
        {"type": "section", "text": {"type": "mrkdwn", "text": summary}},
        {"type": "section", "text": {"type": "mrkdwn", "text": trend}},
        {"type": "divider"},
        {"type": "section", "text": {"type": "mrkdwn", "text": features}},
    ]

    extras = []
    if d["campus"]:
        total = sum(n for _, n in d["campus"]) or 1
        names = {"SEOUL": "서울", "GLOBAL": "글로벌"}
        extras.append("🏫 *캠퍼스 (30일)* " + " · ".join(
            f"{names.get(k, k)} {n / total * 100:.0f}%" for k, n in d["campus"]))
    if d["links"]:
        extras.append("🔗 *인기 바로가기 (7일)* " + " > ".join(f"{name}({n})" for name, n in d["links"]))

    anomalies = []
    for ev, label in {"newtab_open": "이용자", **FEATURE_LABELS}.items():
        cur = d["event_users"].get(ev, {}).get("today", 0)
        base = d["week_users"].get(ev, 0)
        if max(cur, base) < ANOMALY_MIN_USERS or base == 0:
            continue
        change = (cur - base) / base
        if change >= 1.0 or change <= -0.5:
            anomalies.append(f"{label} {change * 100:+.0f}%")
    if anomalies:
        extras.append("📌 *지난주 같은 요일 대비 큰 변화* " + ", ".join(anomalies))

    if extras:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(extras)}})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
        "text": f"전체 = {TRACKING_START} 통계 시작 이후 · GA 집계 지연으로 '오늘'은 실제보다 조금 적을 수 있어요"}]})

    return {"text": title, "blocks": blocks}


def send_to_slack(message: dict) -> None:
    url = os.getenv("SLACK_WEBHOOK_URL")
    if not url:
        raise ReportConfigError("SLACK_WEBHOOK_URL 없음")
    res = requests.post(url, json=message, timeout=10)
    res.raise_for_status()


def run(today: Optional[datetime] = None) -> dict:
    """리포트를 만들어 Slack으로 보낸다. today 기본값은 KST 기준 오늘."""
    if today is None:
        today = datetime.now(KST)
    data = collect(today)
    message = build_message(data)
    send_to_slack(message)
    return {"date": _ymd(today), "users_today": data["users"]["today"]}
