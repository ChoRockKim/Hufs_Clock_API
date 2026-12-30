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

import pytest
import requests
from fastapi import HTTPException, Response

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
        self.before_answer = lambda: None
        self._lock = threading.Lock()

    def request(self, url, **kwargs):
        with self._lock:
            self.calls.append(url)
            self.params[url.rsplit('/', 1)[-1]] = kwargs.get("params")
        self.before_answer()
        for part, result in self.routes.items():
            if part in url:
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
