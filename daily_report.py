"""
종강시계 일일 사용 통계 리포트

GA4 Data API로 오늘 / 최근 7일 / 최근 30일 / 전체 통계를 조회해 Slack Incoming Webhook으로 보낸다.
Vercel Cron(매일 14:00 UTC = 23:00 KST)이 /api/cron/daily-report 를 호출한다.

필요한 환경변수
- GA_PROPERTY_ID          : GA4 속성 ID (숫자)
- GA_SERVICE_ACCOUNT_KEY  : 서비스 계정 JSON 키 전체 (GA 속성에 '뷰어'로 추가돼 있어야 함)
- SLACK_WEBHOOK_URL       : 리포트를 받을 채널의 Incoming Webhook

GA가 느리거나 잠깐 실패하면 다시 시도하고, 캠퍼스 비율·인기 바로가기는 끝내 실패해도 빼고 보낸다.
낮 12시 전에 실행하면 전날 리포트를 만든다 (23시 전송이 실패해 자정을 넘겨 다시 보낼 때를 위한 것).

참고: GA4는 당일 데이터를 몇 시간 늦게 반영할 수 있어서 '오늘' 숫자는 실제보다 조금 적게 나올 수 있다.
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

GA_DATA_API = "https://analyticsdata.googleapis.com/v1beta/properties/{pid}:runReport"
GA_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
KST = timezone(timedelta(hours=9))

# GA 조회 한 번의 제한 시간과 시도 횟수. 모두 최악이어도 Vercel 함수 제한(300초) 안에 끝나야 한다
GA_TIMEOUT = 15
GA_ATTEMPTS = 3
GA_OPTIONAL_ATTEMPTS = 2
GA_RETRY_WAIT = 1
GA_RETRY_STATUS = {429, 500, 502, 503, 504}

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


def _run_report(token: str, body: dict, attempts: Optional[int] = None) -> dict:
    """runReport를 호출한다. 조회만 하므로 시간 초과·연결 실패·일시적 오류는 다시 시도해도 안전하다."""
    pid = os.getenv("GA_PROPERTY_ID")
    if not pid:
        raise ReportConfigError("GA_PROPERTY_ID 없음")
    attempts = attempts or GA_ATTEMPTS
    for attempt in range(1, attempts + 1):
        try:
            res = requests.post(
                GA_DATA_API.format(pid=pid.strip()),
                headers={"Authorization": f"Bearer {token}"},
                json=body,
                timeout=GA_TIMEOUT,
            )
            res.raise_for_status()
            return res.json()
        except requests.RequestException as e:
            status = e.response.status_code if e.response is not None else None
            print(f"[daily-report] GA 조회 실패 {attempt}/{attempts}: {type(e).__name__} {status or ''}")
            if attempt == attempts or (status is not None and status not in GA_RETRY_STATUS):
                raise
            time.sleep(GA_RETRY_WAIT * attempt)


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

    # 5) 캠퍼스 비율(30일) / 인기 바로가기(7일) — 실패하면(맞춤 측정기준 미등록, GA 지연 등) 건너뜀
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
        }, attempts=GA_OPTIONAL_ATTEMPTS))
    except requests.RequestException:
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


def _bar(ratio: float, width: int = 10, fill: str = "🟩", empty: str = "⬜") -> str:
    n = round(max(0.0, min(ratio, 1.0)) * width)
    if ratio > 0 and n == 0:
        n = 1  # 0%가 아니면 최소 한 칸은 보이게
    return fill * n + empty * (width - n)


def _change(cur: int, base: int) -> str:
    if not base:
        return ""
    diff = (cur - base) / base * 100
    arrow = "📈" if diff > 0 else "📉" if diff < 0 else "➖"
    return f"{arrow} {diff:+.0f}%"


def build_message(d: dict) -> dict:
    date = d["date"]
    title = f"📊 종강시계 리포트 · {date.month}/{date.day} ({WEEKDAYS[date.weekday()]})"
    users, newtabs, installs = d["users"], d["newtabs"], d["installs"]

    if users["all"] == 0:
        return {"text": title, "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": title}},
            {"type": "section", "text": {"type": "mrkdwn",
                "text": "아직 수집된 데이터가 없어요. (사용자 업데이트 전이거나 GA 집계 지연일 수 있어요)"}},
        ]}

    def day_users(day: datetime) -> int:
        return d["daily"].get(day.strftime("%Y%m%d"), 0)

    def daily_avg(key: str) -> int:
        s, e = (x.replace("-", "") for x in d["ranges"][key])
        n = _days_in(d["ranges"][key])
        return round(sum(v for k, v in d["daily"].items() if s <= k <= e) / n) if n else 0

    yesterday = day_users(date - timedelta(days=1))
    headline = f"오늘 *{users['today']:,}명*이 종강시계를 열었어요"
    if yesterday:
        headline += f"  (어제 {yesterday:,}명 → {_change(users['today'], yesterday)})"

    per_user = newtabs["today"] / users["today"] if users["today"] else 0
    overview = {"type": "section", "fields": [
        {"type": "mrkdwn", "text": f"*👥 최근 7일 이용자*\n{users['d7']:,}명 · 하루 평균 {daily_avg('d7'):,}명"},
        {"type": "mrkdwn", "text": f"*🗓 최근 30일 이용자*\n{users['d30']:,}명 · 하루 평균 {daily_avg('d30'):,}명"},
        {"type": "mrkdwn", "text": f"*🆕 신규 설치*\n오늘 {installs['today']:,}명 · 7일 {installs['d7']:,}명"},
        {"type": "mrkdwn", "text": f"*🗂 새 탭 열기*\n오늘 {newtabs['today']:,}회 · 1인당 {per_user:.1f}회"},
        {"type": "mrkdwn", "text": f"*📦 전체 누적* ({int(TRACKING_START[5:7])}/{int(TRACKING_START[8:])}부터)\n{users['all']:,}명 · 새 탭 {newtabs['all']:,}회"},
    ]}

    # 최근 7일 일별 이용자 — 가장 많은 날을 10칸으로
    days = [date - timedelta(days=i) for i in range(6, -1, -1)]
    days = [x for x in days if _ymd(x) >= TRACKING_START]
    peak = max((day_users(x) for x in days), default=0) or 1
    trend_lines = [
        f"`{x.month:>2}/{x.day:<2} {WEEKDAYS[x.weekday()]}`  {_bar(day_users(x) / peak, fill='🟦')}  {day_users(x):,}명"
        for x in days
    ]
    trend = "*📈 최근 7일 일별 이용자*\n" + "\n".join(trend_lines)

    # 기능 사용률 — 최근 7일 이용자 중 한 번이라도 쓴 비율
    feats = []
    for ev, label in FEATURE_LABELS.items():
        eu = d["event_users"].get(ev, {})
        if eu.get("d7"):
            feats.append((label, eu.get("d7", 0) / (users["d7"] or 1), eu.get("today", 0) / (users["today"] or 1)))
    feats.sort(key=lambda x: x[1], reverse=True)
    top, rest = feats[:6], feats[6:]
    if top:
        top_rate = top[0][1] or 1  # 1등 기능을 꽉 찬 막대로 — 기능끼리 비교가 잘 보이게
        feature_lines = [
            f"{_bar(r7 / top_rate)}  *{r7 * 100:.0f}%*  {label}  _오늘 {rt * 100:.0f}%_" for label, r7, rt in top
        ]
        features = "*🔥 많이 쓰는 기능*  (최근 7일 이용자 중 사용한 비율)\n" + "\n".join(feature_lines)
        if rest:
            features += "\n_그 외: " + ", ".join(f"{label} {r7 * 100:.0f}%" for label, r7, _ in rest) + "_"
    else:
        features = "*🔥 많이 쓰는 기능*\n아직 기능 사용 기록이 없어요."

    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": title}},
        {"type": "section", "text": {"type": "mrkdwn", "text": headline}},
        overview,
        {"type": "divider"},
        {"type": "section", "text": {"type": "mrkdwn", "text": trend}},
        {"type": "divider"},
        {"type": "section", "text": {"type": "mrkdwn", "text": features}},
    ]

    extra_fields = []
    if d["campus"]:
        total = sum(n for _, n in d["campus"]) or 1
        names = {"SEOUL": "서울", "GLOBAL": "글로벌"}
        extra_fields.append({"type": "mrkdwn", "text": "*🏫 캠퍼스* (30일)\n" + "\n".join(
            f"{names.get(k, k)} {n / total * 100:.0f}%" for k, n in d["campus"])})
    if d["links"]:
        extra_fields.append({"type": "mrkdwn", "text": "*🔗 인기 바로가기* (7일)\n" + "\n".join(
            f"{i}. {name}  ({n}명)" for i, (name, n) in enumerate(d["links"][:3], 1))})
    if extra_fields:
        blocks += [{"type": "divider"}, {"type": "section", "fields": extra_fields}]

    anomalies = []
    for ev, label in {"newtab_open": "이용자", **FEATURE_LABELS}.items():
        cur = d["event_users"].get(ev, {}).get("today", 0)
        base = d["week_users"].get(ev, 0)
        if max(cur, base) < ANOMALY_MIN_USERS or base == 0:
            continue
        change = (cur - base) / base
        if change >= 1.0 or change <= -0.5:
            anomalies.append(f"{label} {_change(cur, base)}")
    if anomalies:
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
            "text": "📌 *지난주 같은 요일보다 크게 달라진 것*\n" + " · ".join(anomalies)}})

    blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
        "text": "23시 기준 · GA 집계 지연으로 '오늘' 숫자는 실제보다 조금 적을 수 있어요"}]})
    return {"text": f"{title} — 오늘 {users['today']:,}명", "blocks": blocks}


def send_to_slack(message: dict) -> None:
    url = os.getenv("SLACK_WEBHOOK_URL")
    if not url:
        raise ReportConfigError("SLACK_WEBHOOK_URL 없음")
    res = requests.post(url, json=message, timeout=10)
    res.raise_for_status()


def run(today: Optional[datetime] = None) -> dict:
    """리포트를 만들어 Slack으로 보낸다. today 기본값은 KST 기준 오늘(낮 12시 전이면 전날)."""
    if today is None:
        today = datetime.now(KST)
        if today.hour < 12:
            today -= timedelta(days=1)
    data = collect(today)
    message = build_message(data)
    send_to_slack(message)
    return {"date": _ymd(today), "users_today": data["users"]["today"]}
