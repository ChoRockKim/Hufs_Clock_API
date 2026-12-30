# -*- coding: utf-8 -*-
"""캐시 정책·크롤링 실패 처리 테스트. 네트워크는 모두 가짜다.

실행: uv run pytest
"""
import calendar
import json
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import requests
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient

import daily_report
import index

SCHEDULE_HTML = """<div id="timeTableList"><ul>
<li><p class="list-date">03.02 ~ 03.02</p><p class="list-content">제1학기 개강</p></li>
<li><p class="list-date">06.15 ~ 06.21</p><p class="list-content">제1학기 기말시험</p></li>
</ul></div>"""
EMPTY_SCHEDULE_HTML = '<div id="timeTableList"><ul></ul></div>'
NOTICE_HTML = """<table><tbody><tr>
<td class="td-subject"><a href="/n/1"><strong>공지</strong></a></td>
<td class="td-date">2026.12.30</td></tr></tbody></table>"""
EMPTY_MENU = {"name": "", "price": ""}
KST = timezone(timedelta(hours=9))
NORMAL_WEEK_NOON = datetime(2026, 12, 23, 12, 30, tzinfo=KST)  # 2026-12-20(일)~12-26(토)


def render_meal_cell(cell):
    """셀 정의를 실제 HUFS 학식 HTML <td>로 만든다."""
    if cell is None:
        return '<td class="no-menu">등록된 메뉴가<br>없습니다.</td>'
    if isinstance(cell, str):
        return cell
    name, price = cell
    return (
        '<td class="menu"><ul>'
        f'<li><strong class="point">{name}</strong></li>'
        '</ul><p class="calorie"></p>'
        f'<p class="pay">{price}</p></td>'
    )


def build_meal_table_html(dates, rows):
    """실제 HUFS getMenu.do 응답 모양(thead 날짜 머리글 포함)의 학식 표 HTML을 만든다."""
    header_cols = "".join(
        f'<th scope="col"><span class="date" id="date_{d.isoformat()}">{d.strftime("%m/%d")}</span></th>'
        for d in dates
    )
    body_rows = []
    for meal_time_html, cells_by_date in rows:
        tds = "".join(render_meal_cell(cells_by_date.get(d)) for d in dates)
        body_rows.append(f"<tr><th>{meal_time_html}</th>{tds}</tr>")
    return (
        "<table>"
        "<caption>메뉴 상세 - 요일/메뉴, 월,화,수,목,금,토</caption>"
        f'<thead><tr><th scope="col">요일/메뉴</th>{header_cols}</tr></thead>'
        f'<tbody>{"".join(body_rows)}</tbody>'
        "</table>"
    )


_DEFAULT_WEEK_DATES = [date(2026, 12, d) for d in range(20, 27)]
MEAL_HTML = build_meal_table_html(
    _DEFAULT_WEEK_DATES,
    [("중식", {date(2026, 12, 21): ("김치알밥", "4,000원")})],
)
NO_MEAL_HTML = build_meal_table_html(_DEFAULT_WEEK_DATES, [("중식", {})])
MAINTENANCE_HTML = "<html><body>점검 중입니다</body></html>"
MAINTENANCE_TABLE_HTML = "<table><tr><td>시스템 점검 중</td></tr></table>"

NO_STORE = "no-store"
DATA_CACHE = "public, max-age=0, s-maxage=1800, stale-while-revalidate=1800"

both_campuses = pytest.mark.parametrize(
    "endpoint, meal_url",
    [(index.get_all_data, "/1/getMenu"), (index.get_global_data, "/2/getMenu")],
    ids=["seoul", "global"],
)


# ===============================================================================
# 가짜 네트워크
# ===============================================================================

def fake_response(text, status=200):
    res = requests.Response()
    res.status_code = status
    res.encoding = "utf-8"
    res._content = text.encode("utf-8")
    res.url = "http://fake"
    return res


class FakeNetwork:
    """URL 일부 → 응답 본문·Response·예외. 동시에 불리므로 호출 기록은 잠그고 남긴다."""

    def __init__(self):
        self.routes = {}
        self.calls = []
        self.params = {}
        self.requests = []
        self.before_answer = lambda: None
        self._lock = threading.Lock()

    def request(self, url, **kwargs):
        with self._lock:
            self.calls.append(url)
            self.params[url.rsplit('/', 1)[-1]] = kwargs.get("params")
            self.requests.append({
                "url": url,
                "params": kwargs.get("params"),
                "data": kwargs.get("data"),
                "headers": kwargs.get("headers"),
                "timeout": kwargs.get("timeout"),
            })
        self.before_answer()
        for part, result in self.routes.items():
            if part in url:
                if callable(result):
                    result = result(url, **kwargs)
                if isinstance(result, Exception):
                    raise result
                return fake_response(result) if isinstance(result, str) else result
        pytest.fail(f"예상하지 못한 요청: {url}")

    def count(self, part):
        return sum(part in url for url in self.calls)


@pytest.fixture(autouse=True)
def block_real_network(monkeypatch):
    """실제 네트워크를 쓰면 실패시킨다.

    pytest.fail 의 예외는 Exception 이 아니라서 index.py 의 `except Exception` 에 삼켜지지 않는다.
    """
    def blocked(*args, **kwargs):
        pytest.fail("테스트가 실제 네트워크를 쓰려고 했습니다.")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


@pytest.fixture(autouse=True)
def empty_schedule_cache(monkeypatch):
    monkeypatch.setattr(index, "_schedule_cache", {"value": None, "expires_at": 0.0})


@pytest.fixture
def net(monkeypatch):
    network = FakeNetwork()
    monkeypatch.setattr(index.requests, "get", network.request)
    monkeypatch.setattr(index.requests, "post", network.request)
    return network


@pytest.fixture
def school(net, set_now):
    """학교 페이지 4개가 모두 정상인 상태(한 달 안의 보통 주 2026-12-23 기준)."""
    set_now(NORMAL_WEEK_NOON)
    net.routes = {"11360": SCHEDULE_HTML, "11281": NOTICE_HTML, "11282": NOTICE_HTML, "getMenu": MEAL_HTML}
    return net


def call(endpoint, **kwargs):
    """엔드포인트를 부르고 (본문, Cache-Control)을 돌려준다."""
    response = Response()
    body = endpoint(response, **kwargs)
    return body, response.headers["cache-control"]


def test_real_network_is_blocked():
    with pytest.raises(pytest.fail.Exception, match="실제 네트워크"):
        requests.get("http://127.0.0.1:9")


# ===============================================================================
# /api/data, /api/global/data
# ===============================================================================

@both_campuses
def test_data_success_is_cached_and_keeps_shape(school, endpoint, meal_url):
    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    if endpoint is index.get_all_data:
        assert list(body) == ["schedule", "notices", "meals", "faculty_meals", "timestamp"]
        assert body["faculty_meals"] == []
    else:
        assert list(body) == ["schedule", "notices", "meals", "timestamp"]
        assert "faculty_meals" not in body
    assert body["schedule"] == {"first_start": "03.02", "first_end": "06.21"}
    assert body["notices"] == [
        {"date": "2026.12.30", "title": "공지", "link": "https://www.hufs.ac.kr/n/1"}] * 2
    assert body["meals"] == [{
        "time": "중식",
        "menus": [{"name": "김치알밥", "price": "4,000원"}, *([EMPTY_MENU] * 5)],
    }]
    assert school.count(meal_url) == (2 if endpoint is index.get_all_data else 1)


@both_campuses
@pytest.mark.parametrize("page", ["11360", "11281", "11282", "getMenu"])
@pytest.mark.parametrize("failure", [
    pytest.param(requests.Timeout("느림"), id="timeout"),
    pytest.param(fake_response("오류", 500), id="http500"),
    pytest.param(MAINTENANCE_HTML, id="maintenance"),
])
def test_data_failure_is_not_cached_and_rest_survives(school, endpoint, meal_url, page, failure):
    school.routes[page] = failure

    body, cache = call(endpoint)

    assert cache == NO_STORE
    assert (body["schedule"] == {}) == (page == "11360")
    assert len(body["notices"]) == (1 if page in ("11281", "11282") else 2)
    assert (body["meals"] == []) == (page == "getMenu")


@both_campuses
def test_schedule_without_dates_is_not_cached(school, endpoint, meal_url):
    school.routes["11360"] = EMPTY_SCHEDULE_HTML

    body, cache = call(endpoint)

    assert cache == NO_STORE
    assert body["schedule"] == {}


@both_campuses
def test_meal_table_without_meal_rows_is_not_cached(school, endpoint, meal_url):
    school.routes["getMenu"] = MAINTENANCE_TABLE_HTML

    body, cache = call(endpoint)

    assert cache == NO_STORE
    assert body["meals"] == []


@both_campuses
def test_legitimately_empty_meals_are_cached(school, endpoint, meal_url):
    school.routes["getMenu"] = NO_MEAL_HTML

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    assert body["meals"] == [{"time": "중식", "menus": [EMPTY_MENU] * 6}]


def test_pages_are_fetched_concurrently(school):
    # 다섯 요청(학사일정·공지 2종·학식·교수회관)이 모두 도착해야 풀리는 벽. 차례로 받으면 시간 초과로 실패한다.
    school.before_answer = threading.Barrier(5, timeout=5).wait

    _, cache = call(index.get_all_data)

    assert cache == DATA_CACHE


# ===============================================================================
# 학사일정 보관
# ===============================================================================

def test_schedule_is_reused_across_endpoints_for_a_day(school, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(index, "time", SimpleNamespace(time=lambda: clock.now))
    first, _ = call(index.get_all_data)
    assert school.count("11360") == 1

    # 보관 중이면 학교 페이지가 죽어 있어도 요청하지 않는다
    clock.now += 24 * 60 * 60 - 1
    school.routes["11360"] = requests.Timeout()
    second, cache = call(index.get_global_data)
    assert school.count("11360") == 1
    assert second["schedule"] == first["schedule"]
    assert cache == DATA_CACHE

    clock.now += 1
    school.routes["11360"] = SCHEDULE_HTML
    call(index.get_all_data)
    assert school.count("11360") == 2


@pytest.mark.parametrize("bad", [
    pytest.param(requests.Timeout(), id="failed"),
    pytest.param(EMPTY_SCHEDULE_HTML, id="empty"),
])
def test_failed_or_empty_schedule_is_not_kept(school, bad):
    school.routes["11360"] = bad
    body, _ = call(index.get_all_data)
    assert body["schedule"] == {}

    school.routes["11360"] = SCHEDULE_HTML
    body, _ = call(index.get_all_data)
    assert school.count("11360") == 2
    assert "first_start" in body["schedule"]


def get_schedule_concurrently(school, requests_count=12):
    """요청이 한꺼번에 들어오고, 그동안 첫 크롤링이 아직 끝나지 않은 상황을 만든다."""
    start = threading.Barrier(requests_count, timeout=5)
    school.before_answer = lambda: time.sleep(0.3)

    def request(_):
        start.wait()
        return index.get_schedule()

    with ThreadPoolExecutor(requests_count) as pool:
        return list(pool.map(request, range(requests_count)))


def test_concurrent_requests_crawl_schedule_once(school):
    results = get_schedule_concurrently(school)

    assert school.count("11360") == 1
    assert results == [{"first_start": "03.02", "first_end": "06.21"}] * 12


def test_concurrent_failure_is_shared_and_next_request_retries(school):
    school.routes["11360"] = requests.Timeout()
    assert get_schedule_concurrently(school) == [None] * 12
    assert school.count("11360") == 1

    school.routes["11360"] = SCHEDULE_HTML
    assert index.get_schedule() == {"first_start": "03.02", "first_end": "06.21"}
    assert school.count("11360") == 2


# ===============================================================================
# /api/library
# ===============================================================================

def test_library_success(net):
    net.routes = {"pyxis-api/2": '{"success": true, "data": {}}'}

    body, cache = call(index.get_library_seats, campus="global")

    assert cache == "s-maxage=60, stale-while-revalidate=60"
    assert body == {"success": True, "data": {}, "campus": "GLOBAL"}


@pytest.mark.parametrize("failure", [
    pytest.param(requests.Timeout("느림"), id="timeout"),
    pytest.param(MAINTENANCE_HTML, id="not-json"),
    pytest.param('{"success": false}', id="success-false"),
    pytest.param(fake_response('{"success": false}', 500), id="http500"),
])
def test_library_failure_is_not_cached(net, failure):
    net.routes = {"pyxis-api": failure}

    body, cache = call(index.get_library_seats, campus="SEOUL")

    assert cache == NO_STORE
    assert not body["success"]


# ===============================================================================
# /api/weather
# ===============================================================================

NOON = datetime(2026, 12, 30, 12, 30, tzinfo=KST)


def weather_json(items):
    return json.dumps({"response": {"body": {"items": {"item": items}}}})


def current_json(temp="3"):
    return weather_json([{"category": "T1H", "obsrValue": temp}])


def forecast_json(now=NOON, without=None):
    """전날 23시 발표분. 오늘은 -6/5, 내일은 -3/3 이고 without 항목은 오늘 것만 뺀다."""
    today, tomorrow = now.strftime("%Y%m%d"), (now + timedelta(days=1)).strftime("%Y%m%d")
    return weather_json([
        {"category": category, "fcstDate": date, "fcstTime": time_, "fcstValue": value}
        for date, category, time_, value in (
            (today, "SKY", "0600", "1"), (today, "TMN", "0600", "-6"), (today, "TMX", "1500", "5"),
            (tomorrow, "SKY", "0600", "4"), (tomorrow, "TMN", "0600", "-3"), (tomorrow, "TMX", "1500", "3"))
        if not (date == today and category == without)])


NO_WEATHER_DATA = '{"response": {"header": {"resultCode": "03"}}}'


@pytest.fixture
def set_now(monkeypatch):
    """index.py 가 보는 현재 시각을 고정한다."""
    def set_to(now):
        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        monkeypatch.setattr(index, "datetime", FrozenDatetime)

    return set_to


@pytest.fixture
def kma(net, set_now):
    """기상청 API 가 모두 정상인 2026-12-30 낮."""
    set_now(NOON)
    net.routes = {"getUltraSrtNcst": current_json(), "getVilageFcst": forecast_json()}
    return net


def test_weather_success(kma, capsys):
    body, cache = call(index.get_weather, campus="SEOUL")

    assert cache == "public, max-age=0, s-maxage=600, stale-while-revalidate=600"
    assert body == {
        "status": "success",
        "campus": "SEOUL",
        "checkTime": "20261230 12",
        "forecastTime": "20261229 23",
        "data": {"temp": "3", "humidity": "-", "rainType": "0", "sky": "1", "tmn": "-6", "tmx": "5"},
    }
    assert list(body) == ["status", "campus", "checkTime", "forecastTime", "data"]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("current, forecast, status", [
    pytest.param(requests.Timeout(), "", "error", id="timeout"),
    pytest.param(fake_response("", 500), "", "error", id="http500"),
    pytest.param("<xml/>", "", "error", id="not-json"),
    pytest.param(NO_WEATHER_DATA, "", "error", id="no-current-data"),
    pytest.param(current_json(), requests.Timeout(), "error", id="forecast-timeout"),
    pytest.param(current_json(), NO_WEATHER_DATA, "success", id="no-forecast-data"),
])
def test_weather_failure_is_not_cached(kma, current, forecast, status):
    kma.routes = {"getUltraSrtNcst": current, "getVilageFcst": forecast}

    body, cache = call(index.get_weather, campus="SEOUL")

    assert cache == NO_STORE
    assert body["status"] == status


def test_weather_with_blank_temperature_is_not_cached(kma):
    kma.routes["getUltraSrtNcst"] = current_json("")

    body, cache = call(index.get_weather, campus="SEOUL")

    assert cache == NO_STORE
    assert body["status"] == "success"
    assert body["data"]["temp"] == ""


@pytest.mark.parametrize("api", ["getUltraSrtNcst", "getVilageFcst"])
@pytest.mark.parametrize("failure, message, log", [
    pytest.param(fake_response("", 500), "날씨 API 서버 에러가 발생했습니다.",
                 "HTTPError (status 500)", id="http500"),
    pytest.param(requests.ConnectionError("자세한 내용"), "알 수 없는 에러가 발생했습니다.",
                 "ConnectionError", id="connection"),
    pytest.param("<xml/>", "날씨 API로부터 받은 데이터가 올바른 JSON 형식이 아닙니다.",
                 "JSONDecodeError", id="not-json"),
])
def test_weather_error_uses_fixed_message(kma, capsys, api, failure, message, log):
    kma.routes[api] = failure

    body, _ = call(index.get_weather, campus="SEOUL")

    assert body == {"status": "error", "message": message}
    assert capsys.readouterr().out == f"Error fetching weather: {log}\n"


@pytest.mark.parametrize("now, announced", [
    pytest.param(NOON, "20261229", id="noon"),
    pytest.param(datetime(2026, 12, 30, 0, 0, 1, tzinfo=KST), "20261229", id="just-after-midnight"),
    pytest.param(datetime(2026, 12, 31, 23, 59, 59, tzinfo=KST), "20261230", id="last-second-of-year"),
    pytest.param(datetime(2027, 1, 1, 0, 0, 1, tzinfo=KST), "20261231", id="new-year"),
])
def test_weather_uses_todays_min_and_max(kma, set_now, now, announced):
    set_now(now)
    kma.routes["getVilageFcst"] = forecast_json(now)

    body, _ = call(index.get_weather, campus="SEOUL")

    assert (body["data"]["tmn"], body["data"]["tmx"]) == ("-6", "5")
    forecast_params = kma.params["getVilageFcst"]
    assert (forecast_params["base_date"], forecast_params["base_time"]) == (announced, "2300")


@pytest.mark.parametrize("missing, expected", [("TMN", ("-", "5")), ("TMX", ("-6", "-"))])
def test_weather_without_min_or_max_keeps_the_rest(kma, missing, expected):
    kma.routes["getVilageFcst"] = forecast_json(without=missing)

    body, cache = call(index.get_weather, campus="SEOUL")

    assert cache == NO_STORE
    assert body["status"] == "success"
    assert (body["data"]["tmn"], body["data"]["tmx"]) == expected
    assert (body["data"]["temp"], body["data"]["sky"]) == ("3", "1")


@pytest.mark.parametrize("campus, grid", [
    ("SEOUL", (61, 127)), ("seoul", (61, 127)), ("GLOBAL", (65, 122)), ("global", (65, 122)),
])
def test_weather_campus_is_case_insensitive(kma, campus, grid):
    body, _ = call(index.get_weather, campus=campus)

    assert body["campus"] == campus
    for api in ("getUltraSrtNcst", "getVilageFcst"):
        assert (kma.params[api]["nx"], kma.params[api]["ny"]) == grid


# ===============================================================================
# /api/app-notices, cron
# ===============================================================================

def test_app_notices():
    body, cache = call(index.get_app_notices)

    assert cache == "public, max-age=0, s-maxage=86400"
    ids = [notice["id"] for notice in body]
    assert ids == sorted(ids, reverse=True)


def test_daily_report_is_imported_only_by_cron():
    # 이미 import 된 모듈의 영향을 받지 않도록 새 프로세스에서 확인한다 (네트워크 차단도 따로 건다)
    code = (
        "import socket, sys\n"
        "socket.getaddrinfo = socket.socket.connect = None\n"
        "import index\n"
        "sys.exit('daily_report' in sys.modules or 'google.auth' in sys.modules)"
    )
    assert subprocess.run([sys.executable, "-c", code], cwd=index.os.path.dirname(index.__file__)).returncode == 0


@pytest.mark.parametrize("error, status", [
    pytest.param(daily_report.ReportConfigError("X"), 500, id="config"),
    pytest.param(requests.Timeout(), 502, id="external-api"),
])
def test_cron_error_status(monkeypatch, error, status):
    def failing_run():
        raise error

    monkeypatch.setenv("CRON_SECRET", "test")
    monkeypatch.setattr(daily_report, "run", failing_run)

    with pytest.raises(HTTPException) as caught:
        index.cron_daily_report("Bearer test")
    assert caught.value.status_code == status


def test_cron_rejects_wrong_secret(monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "test")
    monkeypatch.setattr(daily_report, "run", lambda: pytest.fail("인증 없이 리포트가 실행됐습니다."))

    with pytest.raises(HTTPException) as caught:
        index.cron_daily_report("Bearer wrong")
    assert caught.value.status_code == 401


# ===============================================================================
# /api/timetable/depts, /api/timetable (스토리 A1~A5)
# ===============================================================================

TIMETABLE_DEPTS_CACHE_DAY = "public, max-age=0, s-maxage=86400, stale-while-revalidate=86400"
TIMETABLE_DEPTS_CACHE_HOUR = "public, max-age=0, s-maxage=3600, stale-while-revalidate=3600"
TIMETABLE_DEPTS_ERROR_DETAIL = "학교 서버에서 학과 목록을 가져오지 못했습니다."
TIMETABLE_WIS_EXPECTED_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "Referer": "https://wis.hufs.ac.kr/hufs",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}
DEPT_MNAME_BY_GROUP = {
    "major": "process3_1a",
    "liberal": "process4_1a",
    "basic": "process4_1b",
}


def wis_encoded(payload):
    """학교 WIS 서버처럼 JSON 문자열을 URL 인코딩한다."""
    return quote(json.dumps(payload, ensure_ascii=False))


def default_dept_responses():
    """세 목록 모두 실제 항목을 포함한 정상 WIS 응답."""
    return {
        "process3_1a": wis_encoded({
            "dataCount": 2,
            "data": [
                {"hakkwaName1": "영어학과", "hakkwaCode1": "A4AB2"},
                {"hakkwaName1": "컴퓨터공학부", "hakkwaCode1": "A4CE1"},
            ],
        }),
        "process4_1a": wis_encoded({
            "dataCount": 2,
            "data": [
                {"fieldName2": "전체", "fieldCode2": "3%"},
                {"fieldName2": "인문과학", "fieldCode2": "31"},
            ],
        }),
        "process4_1b": wis_encoded({
            "dataCount": 2,
            "data": [
                {"fieldName2": "전체", "fieldCode2": "7%"},
                {"fieldName2": "기초교양", "fieldCode2": "71"},
            ],
        }),
    }


def route_wis_depts(net, overrides=None):
    """wis.hufs.ac.kr/hufs 요청을 mName별로 가짜 응답에 연결한다."""
    responses = default_dept_responses()
    if overrides:
        responses.update(overrides)

    def handler(url, **kwargs):
        m_name = (kwargs.get("data") or {}).get("mName")
        if m_name not in responses:
            pytest.fail(f"예상하지 못한 mName: {m_name}")
        return responses[m_name]

    net.routes["wis.hufs.ac.kr/hufs"] = handler
    return net


@pytest.fixture
def client():
    return TestClient(index.app)


# -------------------------------------------------------------------------------
# A1. 2027년 1학기 서울 목록 정상 조회, 파라미터 3벌, 동시 요청, dict 단건 정규화
# -------------------------------------------------------------------------------

def test_a1_timetable_depts_seoul_success_and_params(client, net, set_now):
    # When: 2027년 1학기 서울 목록을 요청한다.
    # Then: major, liberal, basic이 이름과 코드("전체"의 3%/7%, 순서 유지)로 오고 하루 캐시된다.
    #       학교로 보낸 파라미터 3벌, 헤더, timeout, 동시 요청도 확인한다.
    # How: 시각을 2026-12-30 KST로 고정하고 Barrier(3)로 3개 동시 요청을 강제한 뒤
    #      실제 HTTP GET 경로로 응답 상태·헤더·본문과 나간 요청 3벌을 검증한다.
    set_now(NOON)
    route_wis_depts(net)
    net.before_answer = threading.Barrier(3, timeout=5).wait

    res = client.get("/api/timetable/depts", params={"year": 2027, "semester": 1, "campus": "H1"})

    assert res.status_code == 200
    assert res.headers["cache-control"] == TIMETABLE_DEPTS_CACHE_DAY
    assert res.json() == {
        "major": [
            {"name": "영어학과", "code": "A4AB2"},
            {"name": "컴퓨터공학부", "code": "A4CE1"},
        ],
        "liberal": [
            {"name": "전체", "code": "3%"},
            {"name": "인문과학", "code": "31"},
        ],
        "basic": [
            {"name": "전체", "code": "7%"},
            {"name": "기초교양", "code": "71"},
        ],
    }

    assert len(net.requests) == 3
    sent_by_mname = {req["data"]["mName"]: req for req in net.requests}
    assert set(sent_by_mname) == {"process3_1a", "process4_1a", "process4_1b"}
    assert sent_by_mname["process3_1a"]["data"] == {
        "mName": "process3_1a",
        "cName": "hufs.stu1.STU1_C008",
        "org_sect": "A",
        "ledg_year": "2027",
        "ledg_sessn": "1",
        "campus": "H1",
    }
    assert sent_by_mname["process4_1a"]["data"] == {
        "mName": "process4_1a",
        "cName": "hufs.stu1.STU1_C008",
        "ledg_year": "2027",
        "ledg_sessn": "1",
        "campus": "H1",
    }
    assert sent_by_mname["process4_1b"]["data"] == {
        "mName": "process4_1b",
        "cName": "hufs.stu1.STU1_C008",
        "ledg_year": "2027",
        "ledg_sessn": "1",
        "campus": "H1",
    }
    for req in net.requests:
        assert req["url"] == "https://wis.hufs.ac.kr/hufs"
        assert req["headers"] == TIMETABLE_WIS_EXPECTED_HEADERS
        assert req["timeout"] == 10


def test_a1_timetable_depts_single_dict_data_normalized(client, net, set_now):
    # When: 1건인 목록의 data가 리스트가 아니라 dict 하나로 온다.
    # Then: 1개 항목의 리스트로 정규화되어 200을 돌려주고, 실제 항목이 있으므로 하루 캐시된다.
    # How: liberal 응답의 data를 dict 하나로 설정하고 GET /api/timetable/depts를 호출한다.
    set_now(NOON)
    route_wis_depts(net, {
        "process4_1a": wis_encoded({
            "dataCount": 1,
            "data": {"fieldName2": "미네르바교양", "fieldCode2": "31"},
        }),
    })

    res = client.get("/api/timetable/depts", params={"year": 2027, "semester": 1, "campus": "H1"})

    assert res.status_code == 200
    assert res.headers["cache-control"] == TIMETABLE_DEPTS_CACHE_DAY
    assert res.json()["liberal"] == [{"name": "미네르바교양", "code": "31"}]


def test_a1_timetable_depts_all_allowed_combinations(client, net, set_now):
    # When: 허용된 연도(2024~2027) × 네 학기(1~4) × 두 캠퍼스(H1, H2) 조합 32건을 모두 요청한다.
    # Then: 32건 모두 200이고, 학교로 나간 요청 3벌에 해당 year·semester·campus 값이 그대로 담긴다.
    # How: 시각을 2026-12-30 KST로 고정하고 32개 조합을 순회하며 GET /api/timetable/depts를 호출해
    #      응답 상태 코드와 각 요청의 ledg_year, ledg_sessn, campus를 검증한다.
    set_now(NOON)
    route_wis_depts(net)

    for year in ("2024", "2025", "2026", "2027"):
        for semester in ("1", "2", "3", "4"):
            for campus in ("H1", "H2"):
                net.requests.clear()
                res = client.get(
                    "/api/timetable/depts",
                    params={"year": year, "semester": semester, "campus": campus},
                )
                assert res.status_code == 200
                assert len(net.requests) == 3
                for req in net.requests:
                    assert req["data"]["ledg_year"] == year
                    assert req["data"]["ledg_sessn"] == semester
                    assert req["data"]["campus"] == campus


# -------------------------------------------------------------------------------
# A2. 셋 중 하나라도 실패·비정상 응답이면 502 + no-store + 고정 문구
# -------------------------------------------------------------------------------

def _dept_failure_payload(group, kind):
    name_key = "hakkwaName1" if group == "major" else "fieldName2"
    code_key = "hakkwaCode1" if group == "major" else "fieldCode2"
    valid_item = {name_key: "영어학과", code_key: "A4AB2"}
    valid_single = {"dataCount": 1, "data": [valid_item]}
    if kind == "connection_error":
        return requests.ConnectionError("SECRET_CONN_ERR")
    if kind == "timeout":
        return requests.Timeout("SECRET_TIMEOUT_ERR")
    if kind == "http_500":
        return fake_response("SECRET_HTTP_500", 500)
    if kind == "http_400_valid_json":
        return fake_response(wis_encoded(valid_single), 400)
    if kind == "http_500_valid_json":
        return fake_response(wis_encoded(valid_single), 500)
    if kind == "not_json":
        return "<html>SECRET_HTML 점검 중</html>"
    if kind == "non_dict_json":
        return wis_encoded(["unexpected"])
    if kind == "missing_data_count":
        return wis_encoded({"data": [valid_item]})
    if kind == "bool_true_data_count":
        return wis_encoded({"dataCount": True, "data": [valid_item]})
    if kind == "bool_false_data_count":
        return wis_encoded({"dataCount": False})
    if kind == "negative_data_count":
        return wis_encoded({"dataCount": -1, "data": []})
    if kind == "str_data_count":
        return wis_encoded({"dataCount": "1", "data": [valid_item]})
    if kind == "zero_count_with_items":
        return wis_encoded({"dataCount": 0, "data": [valid_item]})
    if kind == "zero_count_with_dict":
        return wis_encoded({"dataCount": 0, "data": valid_item})
    if kind == "nonzero_empty_list":
        return wis_encoded({"dataCount": 1, "data": []})
    if kind == "nonzero_null_data":
        return wis_encoded({"dataCount": 1, "data": None})
    if kind == "nonzero_missing_data":
        return wis_encoded({"dataCount": 1})
    if kind == "count_mismatch_fewer":
        return wis_encoded({"dataCount": 2, "data": [valid_item]})
    if kind == "count_mismatch_more":
        return wis_encoded({"dataCount": 1, "data": [valid_item, valid_item]})
    if kind == "count_mismatch_dict":
        return wis_encoded({"dataCount": 2, "data": valid_item})
    if kind == "non_dict_item":
        return wis_encoded({"dataCount": 1, "data": ["bad"]})
    if kind == "null_item":
        return wis_encoded({"dataCount": 1, "data": [None]})
    if kind == "missing_name":
        return wis_encoded({"dataCount": 1, "data": [{code_key: "A4AB2"}]})
    if kind == "missing_code":
        return wis_encoded({"dataCount": 1, "data": [{name_key: "영어학과"}]})
    if kind == "blank_name":
        return wis_encoded({"dataCount": 1, "data": [{name_key: "", code_key: "A4AB2"}]})
    if kind == "whitespace_name":
        return wis_encoded({"dataCount": 1, "data": [{name_key: "   ", code_key: "A4AB2"}]})
    if kind == "empty_code":
        return wis_encoded({"dataCount": 1, "data": [{name_key: "영어학과", code_key: ""}]})
    if kind == "blank_code":
        return wis_encoded({"dataCount": 1, "data": [{name_key: "영어학과", code_key: "   "}]})
    if kind == "non_str_name":
        return wis_encoded({"dataCount": 1, "data": [{name_key: 123, code_key: "A4AB2"}]})
    if kind == "non_str_code":
        return wis_encoded({"dataCount": 1, "data": [{name_key: "영어학과", code_key: 123}]})
    raise ValueError(kind)


DEPT_FAILURE_EXPECTED_LOG = {
    "connection_error": "ConnectionError",
    "timeout": "Timeout",
    "http_500": "HTTPError",
    "http_400_valid_json": "HTTPError",
    "http_500_valid_json": "HTTPError",
    "not_json": "JSONDecodeError",
}


@pytest.mark.parametrize("group", ["major", "liberal", "basic"])
@pytest.mark.parametrize("failure_kind", [
    "connection_error",
    "timeout",
    "http_500",
    "http_400_valid_json",
    "http_500_valid_json",
    "not_json",
    "non_dict_json",
    "missing_data_count",
    "bool_true_data_count",
    "bool_false_data_count",
    "negative_data_count",
    "str_data_count",
    "zero_count_with_items",
    "zero_count_with_dict",
    "nonzero_empty_list",
    "nonzero_null_data",
    "nonzero_missing_data",
    "count_mismatch_fewer",
    "count_mismatch_more",
    "count_mismatch_dict",
    "non_dict_item",
    "null_item",
    "missing_name",
    "missing_code",
    "blank_name",
    "whitespace_name",
    "empty_code",
    "blank_code",
    "non_str_name",
    "non_str_code",
])
def test_a2_timetable_depts_failure_returns_502_no_store(
    client, net, set_now, capsys, group, failure_kind
):
    # When: major, liberal, basic 중 하나라도 실패하거나 비정상 응답을 준다.
    # Then: 전체 응답은 502이고 Cache-Control은 no-store이며, 응답 본문과 로그에 예외 메시지가 나오지 않는다.
    # How: 실패 종류별로 세 목록 각각의 자리에 가짜 오류를 넣고 나머지 둘은 정상 응답으로 둔 채
    #      GET /api/timetable/depts를 호출해 상태 코드·헤더·고정 오류 문구와 capsys 로그를 검증한다.
    set_now(NOON)
    route_wis_depts(net, {DEPT_MNAME_BY_GROUP[group]: _dept_failure_payload(group, failure_kind)})

    res = client.get("/api/timetable/depts", params={"year": 2027, "semester": 1, "campus": "H1"})
    captured = capsys.readouterr()

    assert res.status_code == 502
    assert res.headers["cache-control"] == NO_STORE
    assert res.json() == {"detail": TIMETABLE_DEPTS_ERROR_DETAIL}
    assert "SECRET_" not in res.text
    assert "SECRET_" not in captured.out
    assert captured.err == ""
    if failure_kind in DEPT_FAILURE_EXPECTED_LOG:
        expected_exc = DEPT_FAILURE_EXPECTED_LOG[failure_kind]
        assert captured.out == f"Error fetching timetable depts ({DEPT_MNAME_BY_GROUP[group]}): {expected_exc}\n"
    else:
        assert captured.out == ""


# -------------------------------------------------------------------------------
# A3. 허용되지 않은 연도·학기·캠퍼스 차단, 비정규 표기·중복 차단 및 KST/UTC 연도 경계 확인
# -------------------------------------------------------------------------------

@pytest.mark.parametrize("query", [
    pytest.param({"year": "2023", "semester": "1", "campus": "H1"}, id="year-too-old"),
    pytest.param({"year": "2028", "semester": "1", "campus": "H1"}, id="year-too-future"),
    pytest.param({"year": "abc", "semester": "1", "campus": "H1"}, id="year-not-int"),
    pytest.param({"year": "2026.0", "semester": "1", "campus": "H1"}, id="year-float"),
    pytest.param({"year": " 2026", "semester": "1", "campus": "H1"}, id="year-leading-space"),
    pytest.param({"year": "2026 ", "semester": "1", "campus": "H1"}, id="year-trailing-space"),
    pytest.param({"year": "02026", "semester": "1", "campus": "H1"}, id="year-leading-zero"),
    pytest.param({"year": "+2026", "semester": "1", "campus": "H1"}, id="year-plus-sign"),
    pytest.param({"year": "2_026", "semester": "1", "campus": "H1"}, id="year-underscore"),
    pytest.param({"semester": "1", "campus": "H1"}, id="year-missing"),
    pytest.param({"year": "2027", "semester": "0", "campus": "H1"}, id="semester-0"),
    pytest.param({"year": "2027", "semester": "5", "campus": "H1"}, id="semester-5"),
    pytest.param({"year": "2027", "semester": "x", "campus": "H1"}, id="semester-not-int"),
    pytest.param({"year": "2027", "semester": "1.0", "campus": "H1"}, id="semester-float"),
    pytest.param({"year": "2027", "semester": " 1 ", "campus": "H1"}, id="semester-spaces"),
    pytest.param({"year": "2027", "semester": "01", "campus": "H1"}, id="semester-leading-zero"),
    pytest.param({"year": "2027", "semester": "+1", "campus": "H1"}, id="semester-plus-sign"),
    pytest.param({"year": "2027", "campus": "H1"}, id="semester-missing"),
    pytest.param({"year": "2027", "semester": "1", "campus": "H3"}, id="campus-H3"),
    pytest.param({"year": "2027", "semester": "1", "campus": "h1"}, id="campus-lowercase"),
    pytest.param({"year": "2027", "semester": "1", "campus": "SEOUL"}, id="campus-SEOUL"),
    pytest.param({"year": "2027", "semester": "1", "campus": " H1"}, id="campus-leading-space"),
    pytest.param({"year": "2027", "semester": "1", "campus": ""}, id="campus-empty"),
    pytest.param({"year": "2027", "semester": "1"}, id="campus-missing"),
])
def test_a3_timetable_depts_rejects_invalid_inputs(client, net, set_now, query):
    # When: 허용되지 않은 연도, 학기, 캠퍼스나 비정규 표기(소수·공백·선행 0·+·_)를 보내거나 필수 값을 빠뜨린다.
    # Then: 4xx(400 또는 422)를 돌려주고 학교 서버에는 요청하지 않는다.
    # How: 시각을 2026-12-30 KST로 고정하고 잘못된 쿼리로 GET /api/timetable/depts를 호출해
    #      상태 코드가 400/422인지와 net.calls가 비어 있는지 확인한다.
    set_now(NOON)
    route_wis_depts(net)

    res = client.get("/api/timetable/depts", params=query)

    assert res.status_code in (400, 422)
    assert net.calls == []


@pytest.mark.parametrize("raw_query", [
    pytest.param("year=2020&year=2026&semester=1&campus=H1", id="dup-year-invalid-first"),
    pytest.param("year=2026&year=2026&semester=1&campus=H1", id="dup-year-same"),
    pytest.param("year=2026&semester=9&semester=1&campus=H1", id="dup-semester-invalid-first"),
    pytest.param("year=2026&semester=1&semester=1&campus=H1", id="dup-semester-same"),
    pytest.param("year=2026&semester=1&campus=H3&campus=H1", id="dup-campus-invalid-first"),
    pytest.param("year=2026&semester=1&campus=H1&campus=H1", id="dup-campus-same"),
])
def test_a3_timetable_depts_rejects_duplicate_params(client, net, set_now, raw_query):
    # When: year, semester, campus 중 하나라도 쿼리에 중복으로 들어온다.
    # Then: 4xx를 돌려주고 학교 서버에는 요청하지 않는다.
    # How: 중복 쿼리 문자열을 그대로 GET /api/timetable/depts에 보내 상태 코드와 net.calls를 확인한다.
    set_now(NOON)
    route_wis_depts(net)

    res = client.get(f"/api/timetable/depts?{raw_query}")

    assert res.status_code in (400, 422)
    assert net.calls == []


def test_a3_timetable_depts_ignores_unknown_params(client, net, set_now):
    # When: 허용된 year, semester, campus 외에 모르는 추가 파라미터(중복 포함)가 함께 들어온다.
    # Then: 모르는 파라미터는 무시하고 정상적으로 200을 돌려준다.
    # How: foo=1&foo=2를 붙인 쿼리로 GET /api/timetable/depts를 호출해 200과 3회 학교 호출을 확인한다.
    set_now(NOON)
    route_wis_depts(net)

    res = client.get("/api/timetable/depts?year=2026&semester=1&campus=H1&foo=1&foo=2")

    assert res.status_code == 200
    assert len(net.calls) == 3


@pytest.mark.parametrize("utc_now, allowed_years, rejected_years", [
    pytest.param(
        datetime(2026, 12, 31, 14, 59, 59, tzinfo=timezone.utc),  # 2026-12-31 23:59:59 KST
        (2024, 2027),
        (2023, 2028),
        id="before-kst-new-year",
    ),
    pytest.param(
        datetime(2026, 12, 31, 15, 0, 0, tzinfo=timezone.utc),  # 2027-01-01 00:00:00 KST (UTC는 2026)
        (2025, 2028),
        (2024, 2029),
        id="kst-2027-while-utc-2026",
    ),
])
def test_a3_timetable_depts_year_boundary_uses_kst(
    client, net, set_now, utc_now, allowed_years, rejected_years
):
    # When: KST와 UTC의 해가 같거나 달라지는 연도 경계 시각에 허용 범위 양 끝과 바깥 연도를 요청한다.
    # Then: KST 올해 기준 [올해-2, 올해+1]은 200이고, 바깥 연도는 4xx이며 학교에 요청하지 않는다.
    # How: UTC 시각을 고정해 KST 연도가 바뀌는 순간(2026-12-31 15:00:00 UTC = 2027-01-01 00:00:00 KST)
    #      전후로 경계 연도를 요청해 상태 코드와 학교 호출 횟수를 확인한다.
    set_now(utc_now)
    route_wis_depts(net)

    for year in rejected_years:
        net.calls.clear()
        res = client.get("/api/timetable/depts", params={"year": year, "semester": 1, "campus": "H1"})
        assert res.status_code in (400, 422)
        assert net.calls == []

    for year in allowed_years:
        net.calls.clear()
        res = client.get("/api/timetable/depts", params={"year": year, "semester": 1, "campus": "H1"})
        assert res.status_code == 200
        assert len(net.calls) == 3


# -------------------------------------------------------------------------------
# A4. 구버전 확장 형식 그대로 POST /api/timetable 호환성 유지
# -------------------------------------------------------------------------------

@pytest.mark.parametrize("year, semester", [
    pytest.param("2026", "1", id="legacy-str-2026"),
    pytest.param(2026, 1, id="legacy-int-2026"),
    pytest.param("2021", "1", id="legacy-str-2021"),
    pytest.param(2021, 3, id="legacy-int-2021"),
])
def test_a4_post_timetable_legacy_contract(client, net, set_now, year, semester):
    # When: 구버전 확장(2.2.2 이하) 형식 그대로 POST /api/timetable을 부른다(숫자 year/semester, 2021년 포함).
    # Then: 응답 필드(c_id, c_name, professor, time, area, credit, capacity, note, grade)와 값,
    #       학교로 보내는 파라미터가 기존(origin/main)과 완전히 같다.
    # How: 시각을 2026-12-30 KST로 고정하고 가짜 WIS 강좌 응답을 설정한 뒤
    #      POST /api/timetable로 구버전 본문을 보내 응답 JSON과 전송된 form 파라미터를 비교한다.
    set_now(NOON)
    net.routes["wis.hufs.ac.kr/hufs"] = wis_encoded({
        "dataCount": 1,
        "data": [{
            "lssnCd": "A01101101",
            "subjtNaKr": "영어학개론",
            "empNm": "홍길동",
            "dayTime": "월 1 2 (0101)",
            "comptFldNm": "전공",
            "unitNum": "3",
            "lectrOffrNo": "35",
            "lectrConstNo": "40",
            "etc": "원어강의",
            "dstGrad": "1",
        }],
    })

    body = {
        "year": year,
        "semester": semester,
        "campus": "H1",
        "dept_code": "A4AB2",
        "keyword": "",
        "gubun": "1",
        "professor": "",
        "days": {},
        "times": {},
    }
    res = client.post("/api/timetable", json=body)

    assert res.status_code == 200
    assert res.json() == [{
        "c_id": "A01101101",
        "c_name": "영어학개론",
        "professor": "홍길동",
        "time": "월 1 2 (0101)",
        "area": "전공",
        "credit": "3",
        "capacity": "35/40",
        "note": "원어강의",
        "grade": "1",
    }]

    assert len(net.requests) == 1
    sent = net.requests[0]
    assert sent["url"] == "https://wis.hufs.ac.kr/hufs"
    assert sent["headers"] == TIMETABLE_WIS_EXPECTED_HEADERS
    assert sent["timeout"] == 10
    assert sent["data"] == {
        "mName": "getDataLssnLista",
        "cName": "hufs.stu1.STU1_C009",
        "org_sect": "A",
        "ledg_year": year,
        "ledg_sessn": semester,
        "campus": "H1",
        "crs_strct_cd": "A4AB2",
        "gubun": "1",
        "subjt_nm": "",
        "won": "",
        "cyber": "",
        "emp_nm": "",
        "pf": "%",
        **{f"d{i}": "N" for i in range(1, 7)},
        **{f"t{i}": "N" for i in range(1, 13)},
    }


def test_a4_post_timetable_days_times_and_pf_fallback(client, net, set_now):
    # When: POST /api/timetable에 days·times 필터를 넣고 pf를 빈 문자열("")로 보낸다.
    # Then: 선택한 요일·교시만 "Y"로 학교 요청에 반영되고, 빈 pf는 "%"로 폴백되어 전송된다.
    # How: days={"d1": "Y", "d3": "Y"}, times={"t2": "Y", "t12": "Y"}, pf="" 본문으로
    #      POST /api/timetable을 호출해 학교로 나간 form 파라미터를 검증한다.
    set_now(NOON)
    net.routes["wis.hufs.ac.kr/hufs"] = wis_encoded({"dataCount": 0, "data": []})

    body = {
        "year": "2026",
        "semester": "1",
        "campus": "H1",
        "dept_code": "A4AB2",
        "keyword": "",
        "gubun": "1",
        "professor": "",
        "pf": "",
        "days": {"d1": "Y", "d3": "Y"},
        "times": {"t2": "Y", "t12": "Y"},
    }
    res = client.post("/api/timetable", json=body)

    assert res.status_code == 200
    assert res.json() == []
    assert len(net.requests) == 1
    sent_data = net.requests[0]["data"]
    assert sent_data["pf"] == "%"
    assert sent_data["d1"] == "Y"
    assert sent_data["d3"] == "Y"
    for day_key in ("d2", "d4", "d5", "d6"):
        assert sent_data[day_key] == "N"
    assert sent_data["t2"] == "Y"
    assert sent_data["t12"] == "Y"
    for idx in range(1, 13):
        if idx not in (2, 12):
            assert sent_data[f"t{idx}"] == "N"


def test_a4_post_timetable_keyword_and_professor_params(client, net, set_now):
    # When: POST /api/timetable에 keyword와 professor 검색어를 넣어 부른다.
    # Then: 학교 요청의 subjt_nm과 emp_nm에 넣은 값이 그대로 전달된다.
    # How: keyword="영어", professor="홍길동" 본문으로 POST /api/timetable을 호출해
    #      학교로 전송된 form 파라미터의 subjt_nm, emp_nm 값을 검증한다.
    set_now(NOON)
    net.routes["wis.hufs.ac.kr/hufs"] = wis_encoded({"dataCount": 0, "data": []})

    body = {
        "year": "2026",
        "semester": "1",
        "campus": "H1",
        "dept_code": "A4AB2",
        "keyword": "영어",
        "gubun": "1",
        "professor": "홍길동",
        "days": {},
        "times": {},
    }
    res = client.post("/api/timetable", json=body)

    assert res.status_code == 200
    assert res.json() == []
    assert len(net.requests) == 1
    assert net.requests[0]["data"]["subjt_nm"] == "영어"
    assert net.requests[0]["data"]["emp_nm"] == "홍길동"


def test_a4_post_timetable_single_dict_course(client, net, set_now):
    # When: 학교가 강의 1건 응답의 data를 리스트가 아니라 dict 하나로 돌려준다.
    # Then: 1건짜리 리스트로 정규화되어 기존 응답 필드 9개와 값으로 200을 돌려준다.
    # How: data가 단일 dict인 가짜 WIS 응답을 설정하고 POST /api/timetable을 호출해 응답 JSON을 확인한다.
    set_now(NOON)
    net.routes["wis.hufs.ac.kr/hufs"] = wis_encoded({
        "dataCount": 1,
        "data": {
            "lssnCd": "A01101101",
            "subjtNaKr": "영어학개론",
            "empNm": "홍길동",
            "dayTime": "월 1 2 (0101)",
            "comptFldNm": "전공",
            "unitNum": "3",
            "lectrOffrNo": "35",
            "lectrConstNo": "40",
            "etc": "원어강의",
            "dstGrad": "1",
        },
    })

    body = {
        "year": "2026",
        "semester": "1",
        "campus": "H1",
        "dept_code": "A4AB2",
        "keyword": "",
        "gubun": "1",
        "professor": "",
        "days": {},
        "times": {},
    }
    res = client.post("/api/timetable", json=body)

    assert res.status_code == 200
    assert res.json() == [{
        "c_id": "A01101101",
        "c_name": "영어학개론",
        "professor": "홍길동",
        "time": "월 1 2 (0101)",
        "area": "전공",
        "credit": "3",
        "capacity": "35/40",
        "note": "원어강의",
        "grade": "1",
    }]


# -------------------------------------------------------------------------------
# A5. 미공개 학기(0건 또는 "전체"만 있음)는 200 + 1시간 캐시
# -------------------------------------------------------------------------------

@pytest.mark.parametrize("group", ["major", "liberal", "basic"])
@pytest.mark.parametrize("empty_payload", [
    pytest.param({"dataCount": 0}, id="no-data-key"),
    pytest.param({"dataCount": 0, "data": None}, id="null-data"),
    pytest.param({"dataCount": 0, "data": []}, id="empty-list-data"),
])
def test_a5_timetable_depts_empty_list_caches_one_hour(
    client, net, set_now, group, empty_payload
):
    # When: 아직 공개되지 않은 학기라 일부 목록이 dataCount=0(data 생략 또는 null)으로 온다.
    # Then: HTTP 200이고 해당 목록은 빈 배열이며 1시간만 캐시된다.
    # How: 세 목록 중 하나에 0건 응답을 주고 GET /api/timetable/depts를 호출해
    #      200 상태 코드, 해당 목록의 빈 배열, 1시간 Cache-Control 헤더를 확인한다.
    set_now(NOON)
    route_wis_depts(net, {DEPT_MNAME_BY_GROUP[group]: wis_encoded(empty_payload)})

    res = client.get("/api/timetable/depts", params={"year": 2027, "semester": 3, "campus": "H1"})

    assert res.status_code == 200
    assert res.headers["cache-control"] == TIMETABLE_DEPTS_CACHE_HOUR
    body = res.json()
    assert body[group] == []
    for other in ("major", "liberal", "basic"):
        if other != group:
            assert len(body[other]) == 2


@pytest.mark.parametrize("group, code, as_dict", [
    pytest.param("liberal", "3%", True, id="liberal-3%-dict"),
    pytest.param("liberal", "3%", False, id="liberal-3%-list"),
    pytest.param("basic", "7%", True, id="basic-7%-dict"),
    pytest.param("basic", "7%", False, id="basic-7%-list"),
    pytest.param("major", "3%", False, id="major-3%-list"),
])
def test_a5_timetable_depts_wildcard_only_caches_one_hour(
    client, net, set_now, group, code, as_dict
):
    # When: 일부 목록에 "전체" 항목(코드 3% 또는 7%)만 있고 실제 학과·영역이 없다.
    # Then: HTTP 200이고 응답에는 "전체" 항목을 그대로 넣되 1시간만 캐시된다.
    # How: 지정한 목록만 "전체"(dict 단건 또는 1건 리스트)로 응답하게 하고
    #      GET /api/timetable/depts의 상태 코드·본문·1시간 Cache-Control 헤더를 확인한다.
    set_now(NOON)
    name_key = "hakkwaName1" if group == "major" else "fieldName2"
    code_key = "hakkwaCode1" if group == "major" else "fieldCode2"
    raw_item = {name_key: "전체", code_key: code}
    payload = {"dataCount": 1, "data": raw_item if as_dict else [raw_item]}
    route_wis_depts(net, {DEPT_MNAME_BY_GROUP[group]: wis_encoded(payload)})

    res = client.get("/api/timetable/depts", params={"year": 2027, "semester": 3, "campus": "H1"})

    assert res.status_code == 200
    assert res.headers["cache-control"] == TIMETABLE_DEPTS_CACHE_HOUR
    assert res.json()[group] == [{"name": "전체", "code": code}]


# ===============================================================================
# 학식 요일 정렬·월말/연말 병합 (스토리 M1~M8)
# ===============================================================================

both_campuses_meals = pytest.mark.parametrize(
    "endpoint, meal_url, caf_id",
    [
        (index.get_all_data, "/1/getMenu", "h101"),
        (index.get_global_data, "/2/getMenu", "h203"),
    ],
    ids=["seoul", "global"],
)


def pick_by_extension(meal, target_date):
    """확장이 오늘 메뉴를 고르는 방식 그대로 menus[요일 - 1](월=1..토=6)로 메뉴를 꺼낸다."""
    weekday = target_date.isoweekday()  # 월=1 .. 토=6
    assert 1 <= weekday <= 6
    return meal["menus"][weekday - 1]


def route_meals(school, rows_provider):
    """요청한 연·월·날짜에 맞는 실제 모양 학식 표 HTML을 돌려주는 가짜 학교 응답기."""
    def handler(url, **kwargs):
        data = kwargs.get("data") or {}
        year = int(data["selYear"])
        month = int(data["selMonth"])
        first_day = int(data["selWeekFirstDay"])
        last_day = int(data["selWeekLastDay"])
        last_of_month = calendar.monthrange(year, month)[1]
        if first_day < 1 or last_day > last_of_month or first_day > last_day:
            return "<table><thead><tr><th>요일/메뉴</th></tr></thead><tbody></tbody></table>"
        dates = [date(year, month, day) for day in range(first_day, last_day + 1)]
        result = rows_provider(year, month, dates, data)
        if isinstance(result, (str, requests.Response, Exception)):
            return result
        return build_meal_table_html(dates, result)

    school.routes["getMenu"] = handler
    return school


def get_meal_requests(school, meal_url, caf_id=None):
    return [
        req for req in school.requests
        if meal_url in req["url"] and (caf_id is None or (req["data"] or {}).get("selCafId") == caf_id)
    ]


# -------------------------------------------------------------------------------
# M1. 보통 주: 월~토 6칸이 날짜와 맞고, 요청은 한 번이다
# -------------------------------------------------------------------------------

@both_campuses_meals
def test_m1_normal_week_six_days_and_single_request(school, set_now, endpoint, meal_url, caf_id):
    # When: 한 달 안에 들어가는 보통 주(2026-12-20 일 ~ 2026-12-26 토)의 수요일에 학식을 조회한다.
    # Then: 학교 요청은 한 번만 나가고, 일요일은 제외되며 월~토 6칸이 날짜에 맞게 채워진다.
    #       확장 방식(menus[요일 - 1])으로 월~토를 골랐을 때 각 날짜의 메뉴와 가격이 정확히 나온다.
    # How: 시각을 2026-12-23 12:30 KST로 고정하고 일~토 7일에 서로 다른 메뉴를 둔 가짜 학교 응답으로
    #      엔드포인트를 호출해 캐시 헤더, 요청 횟수·파라미터, 6칸 결과 및 확장 선택 결과를 검증한다.
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))
    daily = {
        date(2026, 12, 20): ("일요일제외메뉴", "1,000원"),
        date(2026, 12, 21): ("월요김치알밥", "4,500원"),
        date(2026, 12, 22): ("화요돈까스", "5,000원"),
        date(2026, 12, 23): ("수요제육덮밥", "5,500원"),
        date(2026, 12, 24): ("목요우동", "4,000원"),
        date(2026, 12, 25): ("금요특식", "6,000원"),
        date(2026, 12, 26): ("토요비빔밥", "4,800원"),
    }
    route_meals(school, lambda y, m, dates, data: [("중식(1)", daily)])

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    reqs = get_meal_requests(school, meal_url, caf_id)
    assert len(reqs) == 1
    assert reqs[0]["data"] == {
        "selCafId": caf_id,
        "selWeekFirstDay": 20,
        "selWeekLastDay": 26,
        "selYear": 2026,
        "selMonth": "12",
        "selDate": "20261223",
    }

    assert len(body["meals"]) == 1
    meal = body["meals"][0]
    assert meal["time"] == "중식(1)"
    assert len(meal["menus"]) == 6
    for day_offset in range(6):
        target = date(2026, 12, 21 + day_offset)
        expected_name, expected_price = daily[target]
        expected = {"name": expected_name, "price": expected_price}
        assert meal["menus"][day_offset] == expected
        assert pick_by_extension(meal, target) == expected


@both_campuses_meals
def test_m1_places_menus_by_header_date_not_column_order(school, set_now, endpoint, meal_url, caf_id):
    # When: 학교 표가 요청한 날짜 7개를 포함하되 열 순서가 역순(토→일)으로 내려온다.
    # Then: 칸의 순서가 아니라 표 머리글(<span class="date" id="date_...">) 날짜 기준으로 월~토 6칸에 배치된다.
    # How: 2026-12-23 KST에 역순 열을 가진 HTML 표를 반환하도록 설정하고
    #      menus[0..5]와 확장 선택 방식(menus[요일 - 1])이 각 날짜의 메뉴와 일치하는지 확인한다.
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))
    daily = {
        date(2026, 12, 20): ("일요일제외", "0원"),
        date(2026, 12, 21): ("월메뉴", "4,100원"),
        date(2026, 12, 22): ("화메뉴", "4,200원"),
        date(2026, 12, 23): ("수메뉴", "4,300원"),
        date(2026, 12, 24): ("목메뉴", "4,400원"),
        date(2026, 12, 25): ("금메뉴", "4,500원"),
        date(2026, 12, 26): ("토메뉴", "4,600원"),
    }
    route_meals(
        school,
        lambda y, m, dates, data: build_meal_table_html(list(reversed(dates)), [("중식", daily)]),
    )

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    meal = body["meals"][0]
    assert len(meal["menus"]) == 6
    for day_offset in range(6):
        target = date(2026, 12, 21 + day_offset)
        expected_name, expected_price = daily[target]
        assert pick_by_extension(meal, target) == {"name": expected_name, "price": expected_price}


def test_m1_preserves_existing_menu_extraction_rules(school, set_now):
    # When: 이벤트 데이(글로벌), 조식 "방학중에는"(서울), ul 없는 li만 있는 칸, "신정"/"운영없음"/"31일은 석식이 없습니다"가 포함된 표를 읽는다.
    # Then: 기존 메뉴 이름·가격 추출 규칙이 그대로 유지되면서 각 날짜 칸에 정확히 들어간다.
    # How: 2026-12-23 KST에서 서울·글로벌 각각 특수 HTML 칸이 섞인 실제 모양 표를 응답하게 하고
    #      각 요일 칸의 name과 price를 확인한다.
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))

    seoul_rows = [
        (
            "조식<br>(08:00<br> ~ <br>10:00)",
            {
                date(2026, 12, 21): (
                    '<td class="menu"><ul><li><strong class="point">방학중에는 운영하지 않습니다</strong></li></ul>'
                    '<p class="pay">1,000원</p></td>'
                ),
                date(2026, 12, 22): (
                    '<td class="menu"><li><strong class="point">단독LI메뉴</strong></li>'
                    '<p class="pay">3,500원</p></td>'
                ),
                date(2026, 12, 23): ("신정 ", ""),
                date(2026, 12, 24): ("31일은 석식이 없습니다", ""),
            },
        ),
    ]
    route_meals(school, lambda y, m, dates, data: seoul_rows)
    seoul_body, seoul_cache = call(index.get_all_data)
    assert seoul_cache == DATA_CACHE
    seoul_menus = seoul_body["meals"][0]["menus"]
    assert seoul_menus == [
        {"name": "방학", "price": "1,000원"},
        {"name": "단독LI메뉴", "price": "3,500원"},
        {"name": "신정", "price": ""},
        {"name": "31일은 석식이 없습니다", "price": ""},
        EMPTY_MENU,
        EMPTY_MENU,
    ]

    global_rows = [
        (
            "일품<br>(10:30<br> ~ <br>14:30)",
            {
                date(2026, 12, 21): (
                    '<td class="menu"><ul>'
                    '<li><strong class="point">** 이벤트 데이 **</strong></li>'
                    '<li>크리스마스 특식<br>치킨까스</li>'
                    '</ul><p class="pay">6,000원</p></td>'
                ),
                date(2026, 12, 22): ("운영없음", "0"),
                date(2026, 12, 23): (
                    '<td class="menu"><li>울없는일반메뉴</li><p class="pay">4,500원</p></td>'
                ),
            },
        ),
    ]
    route_meals(school, lambda y, m, dates, data: global_rows)
    global_body, global_cache = call(index.get_global_data)
    assert global_cache == DATA_CACHE
    global_menus = global_body["meals"][0]["menus"]
    assert global_menus == [
        {"name": "크리스마스 특식\n치킨까스", "price": "6,000원"},
        {"name": "운영없음", "price": "0"},
        {"name": "울없는일반메뉴", "price": "4,500원"},
        EMPTY_MENU,
        EMPTY_MENU,
        EMPTY_MENU,
    ]


# -------------------------------------------------------------------------------
# M2. 연말연시: 2026-12-27(일)~2027-01-02(토) 어느 날에 봐도 결과가 같고 신정은 menus[4]
# -------------------------------------------------------------------------------

@both_campuses_meals
def test_m2_year_end_week_identical_every_day_and_new_year_at_index_4(
    school, set_now, endpoint, meal_url, caf_id
):
    # When: 연말연시 주(2026-12-27 일 ~ 2027-01-02 토)의 7일 중 어느 날에 학식을 조회한다.
    # Then: 7일 모두 동일한 6칸 결과가 나오고 금요일 "신정"은 menus[4]에 있다.
    #       매번 2026-12(27~31)와 2027-01(1~2) 두 요청이 올바른 연·월·날짜·selDate로 나간다.
    # How: 2026-12-27부터 2027-01-02까지 하루씩 시각을 고정해 호출하면서 두 요청 파라미터,
    #      7일 간 결과 동일성, menus[4] == "신정", 확장 방식(menus[요일 - 1]) 선택 결과를 검증한다.
    lunch_by_date = {
        date(2026, 12, 28): ("김치알밥", "4,500원"),
        date(2026, 12, 29): ("치즈돈까스", "5,000원"),
        date(2026, 12, 30): ("부대찌개", "5,500원"),
        date(2026, 12, 31): ("떡국", "5,000원"),
        date(2027, 1, 1): ("신정 ", ""),
        date(2027, 1, 2): None,
    }
    dinner_by_date = {
        date(2026, 12, 28): ("제육볶음", "5,000원"),
        date(2026, 12, 29): ("닭갈비", "5,000원"),
        date(2026, 12, 30): ("순두부찌개", "4,500원"),
        date(2026, 12, 31): ("31일은 석식이 없습니다", ""),
        date(2027, 1, 1): ("신정 ", ""),
        date(2027, 1, 2): None,
    }
    route_meals(
        school,
        lambda y, m, dates, data: [
            ("중식(1)", lunch_by_date),
            ("석식", dinner_by_date),
        ],
    )

    expected_meals = [
        {
            "time": "중식(1)",
            "menus": [
                {"name": "김치알밥", "price": "4,500원"},
                {"name": "치즈돈까스", "price": "5,000원"},
                {"name": "부대찌개", "price": "5,500원"},
                {"name": "떡국", "price": "5,000원"},
                {"name": "신정", "price": ""},
                EMPTY_MENU,
            ],
        },
        {
            "time": "석식",
            "menus": [
                {"name": "제육볶음", "price": "5,000원"},
                {"name": "닭갈비", "price": "5,000원"},
                {"name": "순두부찌개", "price": "4,500원"},
                {"name": "31일은 석식이 없습니다", "price": ""},
                {"name": "신정", "price": ""},
                EMPTY_MENU,
            ],
        },
    ]

    week_dates = [date(2026, 12, 27) + timedelta(days=i) for i in range(7)]
    results_by_day = []
    for current in week_dates:
        school.calls.clear()
        school.requests.clear()
        set_now(datetime(current.year, current.month, current.day, 12, 0, tzinfo=KST))

        body, cache = call(endpoint)

        assert cache == DATA_CACHE
        assert body["meals"] == expected_meals
        results_by_day.append(body["meals"])

        # 금요일(2027-01-01) "신정"은 menus[4]
        assert body["meals"][0]["menus"][4] == {"name": "신정", "price": ""}
        for day_offset in range(6):
            target = date(2026, 12, 28) + timedelta(days=day_offset)
            assert pick_by_extension(body["meals"][0], target) == expected_meals[0]["menus"][day_offset]
            assert pick_by_extension(body["meals"][1], target) == expected_meals[1]["menus"][day_offset]

        reqs = get_meal_requests(school, meal_url, caf_id)
        assert len(reqs) == 2
        sent_payloads = sorted(
            (req["data"] for req in reqs),
            key=lambda d: (d["selYear"], d["selMonth"]),
        )
        assert sent_payloads == [
            {
                "selCafId": caf_id,
                "selWeekFirstDay": 27,
                "selWeekLastDay": 31,
                "selYear": 2026,
                "selMonth": "12",
                "selDate": current.strftime("%Y%m%d"),
            },
            {
                "selCafId": caf_id,
                "selWeekFirstDay": 1,
                "selWeekLastDay": 2,
                "selYear": 2027,
                "selMonth": "01",
                "selDate": current.strftime("%Y%m%d"),
            },
        ]

    assert all(meals == results_by_day[0] for meals in results_by_day)


@both_campuses_meals
def test_m2_cross_month_requests_run_concurrently(school, set_now, endpoint, meal_url, caf_id):
    # When: 두 달에 걸친 연말연시 주(2026-12-30)에 학식을 조회한다.
    # Then: 12월과 1월 두 요청이 동시에 전송되어 둘 다 성공하고 캐시된다.
    # How: getMenu 핸들러 안에 Barrier(2)를 두어 순차 실행이면 타임아웃으로 실패하게 만든다.
    set_now(datetime(2026, 12, 30, 12, 0, tzinfo=KST))
    barrier = threading.Barrier(2, timeout=5)

    def concurrent_rows(y, m, dates, data):
        if data.get("selCafId") == caf_id:
            barrier.wait()
        return [("중식", {date(2027, 1, 1): ("신정", "")})]

    route_meals(school, concurrent_rows)

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    assert body["meals"][0]["menus"][4] == {"name": "신정", "price": ""}


# -------------------------------------------------------------------------------
# M3. 1일이 주 중간인 주(2026-09-27~10-03), 일요일만 지난달(2027-01-31~02-06), 토요일만 다음 달(2026-07-26~08-01)
# -------------------------------------------------------------------------------

@both_campuses_meals
@pytest.mark.parametrize("check_dates, expected_segments, week_monday", [
    pytest.param(
        (date(2026, 9, 30), date(2026, 10, 1)),
        [(2026, "09", 27, 30), (2026, "10", 1, 3)],
        date(2026, 9, 28),
        id="midweek-sep-oct",
    ),
    pytest.param(
        (date(2027, 1, 31), date(2027, 2, 2)),
        [(2027, "02", 1, 6)],
        date(2027, 2, 1),
        id="sunday-only-prev-month-jan-feb",
    ),
    pytest.param(
        (date(2026, 7, 31), date(2026, 8, 1)),
        [(2026, "07", 26, 31), (2026, "08", 1, 1)],
        date(2026, 7, 27),
        id="saturday-only-next-month-jul-aug",
    ),
])
def test_m3_other_cross_month_boundaries(
    school, set_now, endpoint, meal_url, caf_id, check_dates, expected_segments, week_monday
):
    # When: 1일이 주 중간인 주(9/27~10/3), 일요일만 지난달인 주(1/31~2/6), 토요일만 다음 달인 주(7/26~8/1)를
    #       월말과 월초 양쪽 날짜에서 각각 조회한다.
    # Then: 달마다 한 번씩 두 요청이 올바른 연·월·날짜로 나가고, 월말·월초 결과가 동일하며
    #       확장 방식(menus[요일 - 1])으로 월~토를 고를 때 모든 날짜의 메뉴가 정확히 맞는다.
    # How: 각 주의 일~토 7일에 날짜별 고유 메뉴를 두고 월말/월초 두 날짜로 시각을 고정해
    #      전송된 두 요청 파라미터와 6칸 병합 결과를 검증한다.
    week_sunday = week_monday - timedelta(days=1)
    daily = {
        week_sunday + timedelta(days=i): (f"메뉴_{(week_sunday + timedelta(days=i)).isoformat()}", f"{4000 + i * 100}원")
        for i in range(7)
    }
    route_meals(school, lambda y, m, dates, data: [("중식", daily)])

    expected_menus = [
        {"name": daily[week_monday + timedelta(days=i)][0], "price": daily[week_monday + timedelta(days=i)][1]}
        for i in range(6)
    ]

    for current in check_dates:
        school.calls.clear()
        school.requests.clear()
        set_now(datetime(current.year, current.month, current.day, 12, 0, tzinfo=KST))

        body, cache = call(endpoint)

        assert cache == DATA_CACHE
        assert body["meals"] == [{"time": "중식", "menus": expected_menus}]
        for i in range(6):
            target = week_monday + timedelta(days=i)
            assert pick_by_extension(body["meals"][0], target) == expected_menus[i]

        reqs = get_meal_requests(school, meal_url, caf_id)
        assert len(reqs) == len(expected_segments)
        sent_segments = sorted(
            (req["data"]["selYear"], req["data"]["selMonth"], req["data"]["selWeekFirstDay"], req["data"]["selWeekLastDay"])
            for req in reqs
        )
        assert sent_segments == expected_segments
        assert all(req["data"]["selCafId"] == caf_id for req in reqs)
        assert all(req["data"]["selDate"] == current.strftime("%Y%m%d") for req in reqs)


# -------------------------------------------------------------------------------
# M4. 월요일만 빈 주, 주 중간만 빈 주: 뒤 요일이 당겨지지 않는다
# -------------------------------------------------------------------------------

@both_campuses_meals
@pytest.mark.parametrize("empty_offsets", [
    pytest.param({0}, id="monday-only-empty"),
    pytest.param({2, 3}, id="midweek-wed-thu-empty"),
])
def test_m4_empty_days_do_not_shift_following_days(
    school, set_now, endpoint, meal_url, caf_id, empty_offsets
):
    # When: 월요일만 "등록된 메뉴가 없습니다"이거나 주 중간(수·목)만 빈 주를 조회한다.
    # Then: 빈 요일 자리에는 {"name": "", "price": ""}가 들어가고 뒤 요일 메뉴가 앞으로 당겨지지 않는다.
    # How: 2026-12-23 KST 기준으로 지정한 요일만 빈 칸(None)으로 두고 나머지 요일에 고유 메뉴를 배치해
    #      6칸 전체와 확장 선택 방식(menus[요일 - 1]) 결과를 확인한다.
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))
    week_monday = date(2026, 12, 21)
    daily = {}
    expected_menus = []
    for offset in range(6):
        target = week_monday + timedelta(days=offset)
        if offset in empty_offsets:
            daily[target] = None
            expected_menus.append(EMPTY_MENU)
        else:
            daily[target] = (f"메뉴_{offset}", f"{4500 + offset * 100}원")
            expected_menus.append({"name": f"메뉴_{offset}", "price": f"{4500 + offset * 100}원"})

    route_meals(school, lambda y, m, dates, data: [("중식", daily)])

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    assert body["meals"] == [{"time": "중식", "menus": expected_menus}]
    for offset in range(6):
        target = week_monday + timedelta(days=offset)
        assert pick_by_extension(body["meals"][0], target) == expected_menus[offset]


# -------------------------------------------------------------------------------
# M5. 전부 빈 주: 6칸이 모두 빈 값이고 정상 캐시된다
# -------------------------------------------------------------------------------

@both_campuses_meals
@pytest.mark.parametrize("now", [
    pytest.param(datetime(2026, 12, 23, 12, 30, tzinfo=KST), id="normal-week"),
    pytest.param(datetime(2026, 12, 30, 12, 30, tzinfo=KST), id="cross-month-week"),
])
def test_m5_all_empty_week_returns_six_empty_menus_and_caches(
    school, set_now, endpoint, meal_url, caf_id, now
):
    # When: 한 주 전체(보통 주 또는 월말·월초 주)가 모든 식사 행에서 "등록된 메뉴가 없습니다"로 온다.
    # Then: 실패가 아니라 정상 응답(DATA_CACHE)이며 각 식사 행의 menus는 빈 값 6칸이다.
    # How: 모든 칸을 <td class="no-menu">로 채운 표를 응답하게 하고 캐시 헤더와 6칸 빈 값을 검증한다.
    set_now(now)
    route_meals(school, lambda y, m, dates, data: [("조식", {}), ("중식", {})])

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    assert body["meals"] == [
        {"time": "조식", "menus": [EMPTY_MENU] * 6},
        {"time": "중식", "menus": [EMPTY_MENU] * 6},
    ]
    week_monday = now.date() - timedelta(days=(now.date().weekday() + 1) % 7) + timedelta(days=1)
    for meal in body["meals"]:
        for offset in range(6):
            assert pick_by_extension(meal, week_monday + timedelta(days=offset)) == EMPTY_MENU


# -------------------------------------------------------------------------------
# M6. 두 요청 중 앞이나 뒤 하나가 실패하면 meals: [], no-store이고 공지·학사일정은 유지
# -------------------------------------------------------------------------------

def _build_broken_meal_response(kind, dates):
    if kind == "connection_error":
        return requests.ConnectionError("연결 실패")
    if kind == "http_500":
        return fake_response("서버 오류", 500)
    if kind == "maintenance":
        return MAINTENANCE_HTML
    if kind == "missing_header_dates":
        tds = "".join('<td class="no-menu">등록된 메뉴가<br>없습니다.</td>' for _ in dates)
        return f"<table><thead><tr><th>요일/메뉴</th></tr></thead><tbody><tr><th>중식</th>{tds}</tr></tbody></table>"
    if kind == "date_mismatch":
        wrong_dates = [d - timedelta(days=7) for d in dates]
        return build_meal_table_html(wrong_dates, [("중식", {})])
    if kind == "cell_count_mismatch":
        header_cols = "".join(
            f'<th scope="col"><span class="date" id="date_{d.isoformat()}">{d.strftime("%m/%d")}</span></th>'
            for d in dates
        )
        fewer_tds = "".join('<td class="no-menu">등록된 메뉴가<br>없습니다.</td>' for _ in dates[:-1])
        return (
            f'<table><thead><tr><th scope="col">요일/메뉴</th>{header_cols}</tr></thead>'
            f'<tbody><tr><th>중식</th>{fewer_tds}</tr></tbody></table>'
        )
    if kind == "no_meal_rows":
        return build_meal_table_html(dates, [])
    raise ValueError(kind)


@both_campuses_meals
@pytest.mark.parametrize("failed_side", ["first", "second"])
@pytest.mark.parametrize("failure_kind", [
    "connection_error",
    "http_500",
    "maintenance",
    "missing_header_dates",
    "date_mismatch",
    "cell_count_mismatch",
    "no_meal_rows",
])
def test_m6_partial_cross_month_failure_returns_empty_no_store_and_keeps_rest(
    school, set_now, endpoint, meal_url, caf_id, failed_side, failure_kind
):
    # When: 두 달에 걸친 주(2026-12-27~2027-01-02)에서 앞 달(12월) 또는 뒷 달(1월) 요청 중 하나만 실패한다.
    # Then: 반쪽 식단을 내보내지 않고 meals는 [], Cache-Control은 no-store이며
    #       학사일정과 공지 2종은 그대로 온다. 이후 복구되면 다음 요청에서 정상 캐시된다.
    # How: 2026-12-30 KST로 고정하고 앞/뒤 달 중 하나에만 지정 실패(연결 실패·5xx·점검·머리글 누락·
    #      날짜 불일치·칸 수 불일치·행 없음)를 주입해 응답과 캐시 헤더, 복구 후 재시도를 검증한다.
    set_now(datetime(2026, 12, 30, 12, 0, tzinfo=KST))
    failed_month = 12 if failed_side == "first" else 1

    def provider(y, m, dates, data):
        if m == failed_month:
            return _build_broken_meal_response(failure_kind, dates)
        return [("중식", {date(2026, 12, 28): ("김치알밥", "4,500원"), date(2027, 1, 1): ("신정", "")})]

    route_meals(school, provider)

    body, cache = call(endpoint)

    assert cache == NO_STORE
    assert body["meals"] == []
    assert body["schedule"] == {"first_start": "03.02", "first_end": "06.21"}
    assert len(body["notices"]) == 2

    # 복구 후 다음 요청은 정상 응답·캐시된다
    route_meals(
        school,
        lambda y, m, dates, data: [("중식", {date(2026, 12, 28): ("김치알밥", "4,500원"), date(2027, 1, 1): ("신정", "")})],
    )
    recovered, recovered_cache = call(endpoint)
    assert recovered_cache == DATA_CACHE
    assert recovered["meals"][0]["menus"][0] == {"name": "김치알밥", "price": "4,500원"}
    assert recovered["meals"][0]["menus"][4] == {"name": "신정", "price": ""}


# -------------------------------------------------------------------------------
# M7. 한쪽 달에만 있는 식사 행과 순서
# -------------------------------------------------------------------------------

@both_campuses_meals
def test_m7_one_sided_meal_rows_and_school_order_preserved(
    school, set_now, endpoint, meal_url, caf_id
):
    # When: 두 달에 걸친 주에서 어떤 식사 행은 12월에만 있고 다른 식사 행은 1월에만 있으며,
    #       식사 이름 순서는 가나다순이 아니다.
    # Then: 양쪽 달의 식사 행을 th 이름으로 합치되 한쪽 달에만 있는 행도 버리지 않고 없는 날은 빈 칸으로 채운다.
    #       행 순서는 학교가 준 순서를 그대로 따른다.
    # How: 2026-12에는 [중식(1), 연말특식, 조식], 2027-01에는 [중식(1), 조식, 신년특식]을 반환하게 하고
    #      결과 행 순서와 각 행의 월~토 6칸, 확장 선택 방식(menus[요일 - 1]) 결과를 검증한다.
    set_now(datetime(2026, 12, 30, 12, 0, tzinfo=KST))

    def provider(y, m, dates, data):
        if (y, m) == (2026, 12):
            return [
                ("중식(1)", {date(2026, 12, 28): ("12월중식", "4,500원")}),
                ("연말특식", {date(2026, 12, 31): ("연말스테이크", "7,000원")}),
                ("조식", {date(2026, 12, 29): ("12월조식", "1,000원")}),
            ]
        return [
            ("중식(1)", {date(2027, 1, 1): ("1월중식", "4,500원")}),
            ("조식", {date(2027, 1, 2): ("1월조식", "1,000원")}),
            ("신년특식", {date(2027, 1, 1): ("신년떡국", "6,000원")}),
        ]

    route_meals(school, provider)

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    assert [m["time"] for m in body["meals"]] == ["중식(1)", "연말특식", "조식", "신년특식"]

    by_time = {m["time"]: m for m in body["meals"]}
    assert by_time["중식(1)"]["menus"] == [
        {"name": "12월중식", "price": "4,500원"},
        EMPTY_MENU,
        EMPTY_MENU,
        EMPTY_MENU,
        {"name": "1월중식", "price": "4,500원"},
        EMPTY_MENU,
    ]
    assert by_time["연말특식"]["menus"] == [
        EMPTY_MENU,
        EMPTY_MENU,
        EMPTY_MENU,
        {"name": "연말스테이크", "price": "7,000원"},
        EMPTY_MENU,
        EMPTY_MENU,
    ]
    assert by_time["조식"]["menus"] == [
        EMPTY_MENU,
        {"name": "12월조식", "price": "1,000원"},
        EMPTY_MENU,
        EMPTY_MENU,
        EMPTY_MENU,
        {"name": "1월조식", "price": "1,000원"},
    ]
    assert by_time["신년특식"]["menus"] == [
        EMPTY_MENU,
        EMPTY_MENU,
        EMPTY_MENU,
        EMPTY_MENU,
        {"name": "신년떡국", "price": "6,000원"},
        EMPTY_MENU,
    ]

    assert pick_by_extension(by_time["연말특식"], date(2026, 12, 31)) == {"name": "연말스테이크", "price": "7,000원"}
    assert pick_by_extension(by_time["연말특식"], date(2027, 1, 1)) == EMPTY_MENU
    assert pick_by_extension(by_time["신년특식"], date(2026, 12, 31)) == EMPTY_MENU
    assert pick_by_extension(by_time["신년특식"], date(2027, 1, 1)) == {"name": "신년떡국", "price": "6,000원"}


# -------------------------------------------------------------------------------
# M8. 한국 시간 토요일에서 일요일로 넘어가는 순간(UTC와 날짜가 다름)에 주가 바뀐다
# -------------------------------------------------------------------------------

@both_campuses_meals
def test_m8_kst_saturday_to_sunday_rollover_changes_week(
    school, set_now, endpoint, meal_url, caf_id
):
    # When: UTC는 아직 토요일(2026-12-26)이지만 KST가 토요일 23:59:59에서 일요일 00:00:00으로 넘어간다.
    # Then: KST 토요일 23:59:59에는 이전 주(12/20~12/26) 1건만 요청하고,
    #       KST 일요일 00:00:00이 되는 순간(UTC는 2026-12-26 15:00:00) 새 주(12/27~01/02) 2건으로 바뀐다.
    # How: UTC 시각 2026-12-26 14:59:59와 15:00:00으로 각각 시각을 고정해 요청 구간과 메뉴 결과를 확인한다.
    daily = {
        date(2026, 12, 21): ("지난주월요메뉴", "4,000원"),
        date(2026, 12, 28): ("새주월요메뉴", "4,500원"),
        date(2027, 1, 1): ("신정", ""),
    }
    route_meals(school, lambda y, m, dates, data: [("중식", daily)])

    # 2026-12-26 14:59:59 UTC == 2026-12-26 23:59:59 KST (토)
    set_now(datetime(2026, 12, 26, 14, 59, 59, tzinfo=timezone.utc))
    before_body, before_cache = call(endpoint)
    assert before_cache == DATA_CACHE
    before_reqs = get_meal_requests(school, meal_url, caf_id)
    assert len(before_reqs) == 1
    assert before_reqs[0]["data"] == {
        "selCafId": caf_id,
        "selWeekFirstDay": 20,
        "selWeekLastDay": 26,
        "selYear": 2026,
        "selMonth": "12",
        "selDate": "20261226",
    }
    assert pick_by_extension(before_body["meals"][0], date(2026, 12, 21)) == {"name": "지난주월요메뉴", "price": "4,000원"}

    # 2026-12-26 15:00:00 UTC == 2026-12-27 00:00:00 KST (일, UTC는 아직 토요일)
    school.calls.clear()
    school.requests.clear()
    set_now(datetime(2026, 12, 26, 15, 0, 0, tzinfo=timezone.utc))
    after_body, after_cache = call(endpoint)
    assert after_cache == DATA_CACHE
    after_reqs = get_meal_requests(school, meal_url, caf_id)
    assert len(after_reqs) == 2
    sent_segments = sorted(
        (req["data"]["selYear"], req["data"]["selMonth"], req["data"]["selWeekFirstDay"], req["data"]["selWeekLastDay"], req["data"]["selDate"])
        for req in after_reqs
    )
    assert sent_segments == [
        (2026, "12", 27, 31, "20261227"),
        (2027, "01", 1, 2, "20261227"),
    ]
    assert pick_by_extension(after_body["meals"][0], date(2026, 12, 28)) == {"name": "새주월요메뉴", "price": "4,500원"}
    assert pick_by_extension(after_body["meals"][0], date(2027, 1, 1)) == {"name": "신정", "price": ""}


# ===============================================================================
# 학식 보완 4가지 + 교수회관 석식 단위 테스트
# ===============================================================================

@both_campuses_meals
def test_duplicate_meal_names_in_single_table_kept_in_order(school, set_now, endpoint, meal_url, caf_id):
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))
    route_meals(
        school,
        lambda y, m, dates, data: [
            ("중식", {date(2026, 12, 21): ("앞줄김치찌개", "4,500원")}),
            ("석식", {date(2026, 12, 21): ("석식제육", "5,000원")}),
            ("중식", {date(2026, 12, 21): ("뒷줄돈까스", "5,500원")}),
        ],
    )

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    assert [m["time"] for m in body["meals"]] == ["중식", "석식", "중식"]
    assert body["meals"][0]["menus"][0] == {"name": "앞줄김치찌개", "price": "4,500원"}
    assert body["meals"][1]["menus"][0] == {"name": "석식제육", "price": "5,000원"}
    assert body["meals"][2]["menus"][0] == {"name": "뒷줄돈까스", "price": "5,500원"}


@both_campuses_meals
def test_duplicate_meal_names_across_months_matched_by_occurrence(school, set_now, endpoint, meal_url, caf_id):
    set_now(datetime(2026, 12, 30, 12, 0, tzinfo=KST))

    def provider(y, m, dates, data):
        if (y, m) == (2026, 12):
            return [
                ("중식", {date(2026, 12, 28): ("12월앞줄", "4,500원")}),
                ("중식", {date(2026, 12, 28): ("12월뒷줄", "5,500원")}),
            ]
        return [
            ("중식", {date(2027, 1, 1): ("1월앞줄", "4,500원")}),
            ("중식", {date(2027, 1, 1): ("1월뒷줄", "5,500원")}),
        ]

    route_meals(school, provider)

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    assert [m["time"] for m in body["meals"]] == ["중식", "중식"]
    assert body["meals"][0]["menus"][0] == {"name": "12월앞줄", "price": "4,500원"}
    assert body["meals"][0]["menus"][4] == {"name": "1월앞줄", "price": "4,500원"}
    assert body["meals"][1]["menus"][0] == {"name": "12월뒷줄", "price": "5,500원"}
    assert body["meals"][1]["menus"][4] == {"name": "1월뒷줄", "price": "5,500원"}


@both_campuses_meals
@pytest.mark.parametrize("span_kind", [
    pytest.param("td_colspan", id="td-colspan-2"),
    pytest.param("td_rowspan", id="td-rowspan-2"),
    pytest.param("th_rowspan", id="body-th-rowspan-2"),
    pytest.param("header_colspan", id="header-th-colspan-2"),
    pytest.param("missing_th", id="row-without-th"),
    pytest.param("blank_th", id="row-with-blank-th"),
])
def test_merged_cells_or_missing_th_fail_and_do_not_cache(
    school, set_now, endpoint, meal_url, caf_id, span_kind
):
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))

    def provider(y, m, dates, data):
        header_cols = "".join(
            f'<th scope="col"><span class="date" id="date_{d.isoformat()}">{d.strftime("%m/%d")}</span></th>'
            for d in dates
        )
        tds = "".join('<td class="no-menu">등록된 메뉴가<br>없습니다.</td>' for _ in dates)
        if span_kind == "td_colspan":
            bad_tds = '<td colspan="2" class="no-menu">등록된 메뉴가<br>없습니다.</td>' + "".join(
                '<td class="no-menu">등록된 메뉴가<br>없습니다.</td>' for _ in dates[1:]
            )
            return f"<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{bad_tds}</tr></tbody></table>"
        if span_kind == "td_rowspan":
            bad_tds = '<td rowspan="2" class="no-menu">등록된 메뉴가<br>없습니다.</td>' + "".join(
                '<td class="no-menu">등록된 메뉴가<br>없습니다.</td>' for _ in dates[1:]
            )
            return f"<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{bad_tds}</tr></tbody></table>"
        if span_kind == "th_rowspan":
            return f'<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th rowspan="2">중식</th>{tds}</tr></tbody></table>'
        if span_kind == "header_colspan":
            return f'<table><thead><tr><th colspan="2">요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{tds}</tr></tbody></table>'
        if span_kind == "missing_th":
            return f"<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{tds}</tr><tr>{tds}</tr></tbody></table>"
        if span_kind == "blank_th":
            return f"<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{tds}</tr><tr><th>   </th>{tds}</tr></tbody></table>"
        raise ValueError(span_kind)

    route_meals(school, provider)

    body, cache = call(endpoint)

    assert cache == NO_STORE
    assert body["meals"] == []


@both_campuses_meals
def test_colspan_and_rowspan_one_are_allowed(school, set_now, endpoint, meal_url, caf_id):
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))

    def provider(y, m, dates, data):
        header_cols = "".join(
            f'<th scope="col" colspan="1"><span class="date" id="date_{d.isoformat()}">{d.strftime("%m/%d")}</span></th>'
            for d in dates
        )
        tds = "".join(
            '<td colspan="1" rowspan="1" class="menu"><ul><li><strong class="point">김치알밥</strong></li></ul><p class="pay">4,500원</p></td>'
            if d == date(2026, 12, 21)
            else '<td colspan="1" rowspan="1" class="no-menu">등록된 메뉴가<br>없습니다.</td>'
            for d in dates
        )
        return f'<table><thead><tr><th rowspan="1">요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th rowspan="1">중식</th>{tds}</tr></tbody></table>'

    route_meals(school, provider)

    body, cache = call(endpoint)

    assert cache == DATA_CACHE
    assert body["meals"][0]["menus"][0] == {"name": "김치알밥", "price": "4,500원"}


def test_faculty_meals_dinner_only_and_isolation(school, set_now):
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))

    def provider(y, m, dates, data):
        if data.get("selCafId") == "h102":
            return [
                ("중식(11:00~13:30)", {date(2026, 12, 21): ("교수중식", "7,000원")}),
                ("석식(17:00~18:30)", {date(2026, 12, 23): ("치즈포크커틀릿(돈정육:국내산)", "6,500원")}),
            ]
        return [("중식", {date(2026, 12, 21): ("학식김치알밥", "4,500원")})]

    route_meals(school, provider)

    body, cache = call(index.get_all_data)

    assert cache == DATA_CACHE
    assert body["meals"] == [{
        "time": "중식",
        "menus": [{"name": "학식김치알밥", "price": "4,500원"}, *([EMPTY_MENU] * 5)],
    }]
    assert body["faculty_meals"] == [{
        "time": "석식(17:00~18:30)",
        "menus": [
            EMPTY_MENU,
            EMPTY_MENU,
            {"name": "치즈포크커틀릿(돈정육:국내산)", "price": "6,500원"},
            EMPTY_MENU,
            EMPTY_MENU,
            EMPTY_MENU,
        ],
    }]


@pytest.mark.parametrize("h102_response", [
    pytest.param(requests.ConnectionError("연결 실패"), id="conn-error"),
    pytest.param(requests.Timeout("느림"), id="timeout"),
    pytest.param(fake_response("오류", 500), id="http500"),
    pytest.param(MAINTENANCE_HTML, id="maintenance"),
    pytest.param([("중식(11:00~13:30)", {date(2026, 12, 21): ("교수중식", "7,000원")})], id="no-dinner-row"),
    pytest.param([("중식(11:00~13:30)", {}), ("석식(17:00~18:30)", {})], id="all-empty-dinner"),
])
def test_faculty_meals_failure_or_empty_does_not_affect_rest(school, set_now, h102_response):
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))

    def provider(y, m, dates, data):
        if data.get("selCafId") == "h102":
            return h102_response
        return [("중식", {date(2026, 12, 21): ("학식김치알밥", "4,500원")})]

    route_meals(school, provider)

    body, cache = call(index.get_all_data)

    assert cache == DATA_CACHE
    assert body["faculty_meals"] == []
    assert body["meals"] == [{
        "time": "중식",
        "menus": [{"name": "학식김치알밥", "price": "4,500원"}, *([EMPTY_MENU] * 5)],
    }]
    assert body["schedule"] == {"first_start": "03.02", "first_end": "06.21"}
    assert len(body["notices"]) == 2


def test_student_meals_failure_keeps_faculty_meals_and_sets_no_store(school, set_now):
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))

    def provider(y, m, dates, data):
        if data.get("selCafId") == "h101":
            return fake_response("오류", 500)
        return [("석식(17:00~18:30)", {date(2026, 12, 23): ("치즈포크커틀릿", "6,500원")})]

    route_meals(school, provider)

    body, cache = call(index.get_all_data)

    assert cache == NO_STORE
    assert body["meals"] == []
    assert body["faculty_meals"] == [{
        "time": "석식(17:00~18:30)",
        "menus": [
            EMPTY_MENU,
            EMPTY_MENU,
            {"name": "치즈포크커틀릿", "price": "6,500원"},
            EMPTY_MENU,
            EMPTY_MENU,
            EMPTY_MENU,
        ],
    }]


def test_global_data_has_no_faculty_meals_and_never_requests_h102(school, set_now):
    set_now(datetime(2026, 12, 23, 12, 30, tzinfo=KST))
    route_meals(school, lambda y, m, dates, data: [("중식", {date(2026, 12, 21): ("글로벌메뉴", "5,000원")})])

    body, cache = call(index.get_global_data)

    assert cache == DATA_CACHE
    assert "faculty_meals" not in body
    assert all((req["data"] or {}).get("selCafId") != "h102" for req in school.requests)
