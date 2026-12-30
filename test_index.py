# -*- coding: utf-8 -*-
"""캐시 정책·크롤링 실패 처리 테스트. 네트워크는 모두 가짜다.

실행: uv run pytest
"""
import json
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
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
MEAL_HTML = """<table><tr><th>중식</th>
<td><ul><li><strong class="point">김치알밥</strong></li></ul><p class="pay">4,000원</p></td></tr></table>"""
NO_MEAL_HTML = "<table><tr><th>중식</th><td>등록된 메뉴가 없습니다.</td></tr></table>"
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
def school(net):
    """학교 페이지 4개가 모두 정상인 상태."""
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
    assert list(body) == ["schedule", "notices", "meals", "timestamp"]
    assert body["schedule"] == {"first_start": "03.02", "first_end": "06.21"}
    assert body["notices"] == [
        {"date": "2026.12.30", "title": "공지", "link": "https://www.hufs.ac.kr/n/1"}] * 2
    assert body["meals"] == [{"time": "중식", "menus": [{"name": "김치알밥", "price": "4,000원"}]}]
    assert school.count(meal_url) == 1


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
    assert body["meals"] == [{"time": "중식", "menus": []}]


def test_pages_are_fetched_concurrently(school):
    # 네 요청이 모두 도착해야 풀리는 벽. 차례로 받으면 시간 초과로 실패한다.
    school.before_answer = threading.Barrier(4, timeout=5).wait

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

KST = timezone(timedelta(hours=9))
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
