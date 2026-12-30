# -*- coding: utf-8 -*-
"""캐시 정책·크롤링 실패 처리 테스트. 네트워크는 모두 가짜다.

실행: python -m unittest -v
"""
import contextlib
import io
import json
import subprocess
import sys
import threading
import unittest
from unittest import mock

import requests
from fastapi import Response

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

NO_STORE = "no-store"
DATA_CACHE = "public, max-age=0, s-maxage=1800, stale-while-revalidate=1800"


def fake_response(text="", status=200):
    res = requests.Response()
    res.status_code = status
    res.encoding = "utf-8"
    res._content = text.encode("utf-8")
    res.url = "http://fake"
    return res


class FakeNetwork:
    """URL 일부 → 응답 본문·Response·예외. 동시에 불리므로 호출 기록은 잠그고 남긴다."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, url, **kwargs):
        with self._lock:
            self.calls.append(url)
        for part, result in self.routes.items():
            if part in url:
                if isinstance(result, Exception):
                    raise result
                return fake_response(result) if isinstance(result, str) else result
        raise AssertionError(f"예상하지 못한 요청: {url}")

    def count(self, part):
        return sum(part in url for url in self.calls)


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        index._schedule_cache.update(value=None, expires_at=0.0)

    def call(self, endpoint, routes, **kwargs):
        """엔드포인트를 부르고 (본문, Cache-Control, 가짜 네트워크)를 돌려준다."""
        net = FakeNetwork(routes)
        response = Response()
        with mock.patch.object(index.requests, "get", net), \
                mock.patch.object(index.requests, "post", net), \
                contextlib.redirect_stdout(io.StringIO()):
            body = endpoint(response, **kwargs)
        return body, response.headers["cache-control"], net


def data_routes(overrides=None):
    return {"11360": SCHEDULE_HTML, "11281": NOTICE_HTML, "11282": NOTICE_HTML, "getMenu": MEAL_HTML,
            **(overrides or {})}


class DataTest(ApiTestCase):
    ENDPOINTS = (index.get_all_data, index.get_global_data)

    def test_success_is_cached_and_keeps_shape(self):
        for endpoint, campus in zip(self.ENDPOINTS, ("/1/getMenu", "/2/getMenu")):
            with self.subTest(endpoint.__name__):
                body, cache, net = self.call(endpoint, data_routes())
                self.assertEqual(cache, DATA_CACHE)
                self.assertEqual(list(body), ["schedule", "notices", "meals", "timestamp"])
                self.assertEqual(body["schedule"], {"first_start": "03.02", "first_end": "06.21"})
                self.assertEqual(body["notices"], [
                    {"date": "2026.12.30", "title": "공지", "link": "https://www.hufs.ac.kr/n/1"}] * 2)
                self.assertEqual(body["meals"], [
                    {"time": "중식", "menus": [{"name": "김치알밥", "price": "4,000원"}]}])
                self.assertEqual(net.count(campus), 1)

    def test_any_failure_is_not_cached_and_rest_survives(self):
        failures = {
            "timeout": requests.Timeout("느림"),
            "http500": fake_response("오류", 500),
            "maintenance": MAINTENANCE_HTML,
        }
        for endpoint in self.ENDPOINTS:
            for page in ("11360", "11281", "11282", "getMenu"):
                for name, failure in failures.items():
                    with self.subTest(endpoint=endpoint.__name__, page=page, failure=name):
                        self.setUp()
                        body, cache, _ = self.call(endpoint, data_routes({page: failure}))
                        self.assertEqual(cache, NO_STORE)
                        self.assertEqual(body["schedule"] == {}, page == "11360")
                        self.assertEqual(len(body["notices"]), 1 if page in ("11281", "11282") else 2)
                        self.assertEqual(body["meals"] == [], page == "getMenu")

    def test_legitimately_empty_meals_are_cached(self):
        for endpoint in self.ENDPOINTS:
            with self.subTest(endpoint.__name__):
                body, cache, _ = self.call(endpoint, data_routes({"getMenu": NO_MEAL_HTML}))
                self.assertEqual(cache, DATA_CACHE)
                self.assertEqual(body["meals"], [{"time": "중식", "menus": []}])

    def test_pages_are_fetched_concurrently(self):
        # 네 요청이 모두 도착해야 풀리는 벽. 차례로 받으면 시간 초과로 실패한다.
        barrier = threading.Barrier(4, timeout=5)
        net = FakeNetwork(data_routes())

        def wait_then_answer(url, **kwargs):
            barrier.wait()
            return net(url, **kwargs)

        response = Response()
        with mock.patch.object(index.requests, "get", wait_then_answer), \
                mock.patch.object(index.requests, "post", wait_then_answer), \
                contextlib.redirect_stdout(io.StringIO()):
            index.get_all_data(response)
        self.assertEqual(response.headers["cache-control"], DATA_CACHE)


class ScheduleCacheTest(ApiTestCase):
    def test_reused_across_endpoints_for_a_day(self):
        with mock.patch.object(index.time, "time", return_value=1000.0) as clock:
            first, _, _ = self.call(index.get_all_data, data_routes())

            clock.return_value += 24 * 60 * 60 - 1
            # 보관 중이면 학교 페이지가 죽어 있어도 요청하지 않는다
            second, cache, net = self.call(index.get_global_data, data_routes({"11360": requests.Timeout()}))
            self.assertEqual(net.count("11360"), 0)
            self.assertEqual(second["schedule"], first["schedule"])
            self.assertEqual(cache, DATA_CACHE)

            clock.return_value += 1
            _, _, net = self.call(index.get_all_data, data_routes())
            self.assertEqual(net.count("11360"), 1)

    def test_failed_or_empty_schedule_is_not_kept(self):
        for name, bad in (("failed", requests.Timeout()), ("empty", EMPTY_SCHEDULE_HTML)):
            with self.subTest(name):
                self.setUp()
                body, _, _ = self.call(index.get_all_data, data_routes({"11360": bad}))
                self.assertEqual(body["schedule"], {})
                body, _, net = self.call(index.get_all_data, data_routes())
                self.assertEqual(net.count("11360"), 1)
                self.assertIn("first_start", body["schedule"])


class LibraryTest(ApiTestCase):
    def test_success(self):
        body, cache, _ = self.call(
            index.get_library_seats, {"pyxis-api/2": '{"success": true, "data": {}}'}, campus="global")
        self.assertEqual(cache, "s-maxage=60, stale-while-revalidate=60")
        self.assertEqual(body, {"success": True, "data": {}, "campus": "GLOBAL"})

    def test_failures_are_not_cached(self):
        for failure in (requests.Timeout("느림"), MAINTENANCE_HTML, '{"success": false}',
                        fake_response('{"success": false}', 500)):
            with self.subTest(repr(failure)):
                body, cache, _ = self.call(index.get_library_seats, {"pyxis-api": failure}, campus="SEOUL")
                self.assertEqual(cache, NO_STORE)
                self.assertFalse(body["success"])


def weather_json(items):
    return json.dumps({"response": {"body": {"items": {"item": items}}}})


class WeatherTest(ApiTestCase):
    CURRENT = weather_json([{"category": "T1H", "obsrValue": "3"}])

    def forecast(self):
        tomorrow = (index.datetime.now(index.timezone(index.timedelta(hours=9)))
                    + index.timedelta(days=1)).strftime("%Y%m%d")
        return weather_json([
            {"category": category, "fcstDate": tomorrow, "fcstTime": "0600", "fcstValue": value}
            for category, value in (("SKY", "1"), ("TMN", "-2"), ("TMX", "5"))])

    def test_success(self):
        body, cache, _ = self.call(
            index.get_weather, {"getUltraSrtNcst": self.CURRENT, "getVilageFcst": self.forecast()}, campus="SEOUL")
        self.assertEqual(cache, "public, max-age=0, s-maxage=600, stale-while-revalidate=600")
        self.assertEqual(list(body), ["status", "campus", "checkTime", "forecastTime", "data"])
        self.assertEqual(body["data"], {
            "temp": "3", "humidity": "-", "rainType": "0", "sky": "1", "tmn": "-2", "tmx": "5"})

    def test_errors_are_not_cached(self):
        no_data = '{"response": {"header": {"resultCode": "03"}}}'
        for name, current, forecast, status in (
            ("timeout", requests.Timeout(), "", "error"),
            ("http500", fake_response("", 500), "", "error"),
            ("not json", "<xml/>", "", "error"),
            ("no current data", no_data, "", "error"),
            ("forecast timeout", self.CURRENT, requests.Timeout(), "error"),
            ("no forecast data", self.CURRENT, no_data, "success"),
        ):
            with self.subTest(name):
                body, cache, _ = self.call(
                    index.get_weather, {"getUltraSrtNcst": current, "getVilageFcst": forecast}, campus="SEOUL")
                self.assertEqual(cache, NO_STORE)
                self.assertEqual(body["status"], status)


class MiscTest(ApiTestCase):
    def test_app_notices(self):
        body, cache, _ = self.call(index.get_app_notices, {})
        self.assertEqual(cache, "public, max-age=0, s-maxage=86400")
        ids = [notice["id"] for notice in body]
        self.assertEqual(ids, sorted(ids, reverse=True))

    def test_daily_report_is_imported_only_by_cron(self):
        code = "import sys, index; sys.exit('daily_report' in sys.modules or 'google.auth' in sys.modules)"
        self.assertEqual(subprocess.run([sys.executable, "-c", code]).returncode, 0)

    def test_cron_error_handling(self):
        import daily_report
        with mock.patch.dict(index.os.environ, {"CRON_SECRET": "test"}):
            for error, status in ((daily_report.ReportConfigError("X"), 500), (requests.Timeout(), 502)):
                with mock.patch.object(daily_report, "run", side_effect=error), \
                        self.assertRaises(index.HTTPException) as caught:
                    index.cron_daily_report("Bearer test")
                self.assertEqual(caught.exception.status_code, status)
            with mock.patch.object(daily_report, "run") as run, self.assertRaises(index.HTTPException) as caught:
                index.cron_daily_report("Bearer wrong")
            self.assertEqual(caught.exception.status_code, 401)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
