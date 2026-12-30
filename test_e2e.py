# -*- coding: utf-8 -*-
"""교수회관 석식·학식 보완 e2e 테스트.

실제 API 서버(uvicorn)를 별도 프로세스로 띄우고, 로컬 가짜 학교 HTTP 서버를 붙여
진짜 HTTP 요청으로 스토리보드(S1~S16)를 검증한다. 외부 네트워크는 차단된다.

스토리보드:
| 번호 | Given | When | Then |
|---|---|---|---|
| S1 | 이번 주 교수회관 석식이 평일마다 있다 | 서울 데이터를 요청한다 | faculty_meals에 석식 한 줄이 월~토 6칸으로 날짜에 맞게 오고 중식은 없다 |
| S2 | 이번 주 석식이 수요일만 있다 | 서울 데이터를 요청한다 | 수요일 칸만 차 있고 나머지는 빈 값이다 |
| S3 | 석식이 모두 비었다(공사 중) | 서울 데이터를 요청한다 | faculty_meals는 []이고 나머지는 평소와 같다 |
| S4 | 교수회관 요청만 실패한다(연결 실패, 5xx, 점검 페이지, 느린 응답) | 서울 데이터를 요청한다 | faculty_meals는 []이고 학식, 공지, 학사일정, 캐시 헤더는 평소와 같다 |
| S5 | 학식 요청만 실패한다 | 서울 데이터를 요청한다 | meals는 [], no-store이고 교수회관 석식은 온다 |
| S6 | 한 주가 두 달에 걸친다(2026-12-27~2027-01-02) | 12월 31일과 1월 1일에 각각 요청한다 | 학식과 교수회관 모두 두 달의 메뉴가 맞는 요일에 있다 |
| S7 | 글로벌캠퍼스 사용자다 | 글로벌 데이터를 요청한다 | faculty_meals 필드가 없고 교수회관 요청도 나가지 않는다 |
| S8 | 업데이트하지 않은 확장 사용자다 | 서울 데이터를 받아 meals를 요일로 고른다 | 교수회관이 섞이지 않고 지금과 같은 학식이 나온다 |
| S9 | 학식 표에 같은 식사 이름이 두 줄 있다 | 데이터를 요청한다 | 두 줄이 순서대로 모두 온다 |
| S10 | 일요일만 지난달인 주다 | 데이터를 요청한다 | 지난달 요청 없이 월~토가 모두 온다 |
| S11 | 학식 표에 합쳐진 칸이나 이름 없는 줄이 있다 | 데이터를 요청한다 | meals는 [], no-store다 |
| S12 | 학교가 모두 정상이다 | 앱이 쓰는 다른 경로를 차례로 요청한다 | 공지, 도서관, 시간표, 학과 목록이 지금과 같다 |
| S13 | 교수회관 표에 중식만 있고 석식 행이 없다 | 서울 데이터를 요청한다 | faculty_meals는 []이고 나머지와 캐시 헤더는 평소와 같다 |
| S14 | 두 달에 걸친 주의 학식 표에 같은 식사 이름이 두 줄씩 있다 | 데이터를 요청한다 | 같은 이름끼리 나온 순서대로 두 달 메뉴가 합쳐져 온다 |
| S15 | 교수회관과 다른 학교 페이지들이 동시에 도착해야 풀린다 | 서울 데이터를 요청한다 | 교수회관 크롤링이 다른 크롤링과 동시에 실행되어 모두 응답한다 |
| S16 | 두 달에 걸친 주에서 교수회관 한 달 요청만 실패한다 | 서울 데이터를 요청한다 | faculty_meals는 []이고 학식·공지·학사일정·캐시 헤더는 평소와 같다 |

실행: uv run pytest
"""
import argparse
import calendar
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

import pytest
import requests

KST = timezone(timedelta(hours=9))
DEFAULT_NOW = datetime(2026, 12, 23, 12, 30, tzinfo=KST)  # 2026-12-20(일)~12-26(토)
EMPTY_MENU = {"name": "", "price": ""}
DATA_CACHE = "public, max-age=0, s-maxage=1800, stale-while-revalidate=1800"
NO_STORE = "no-store"

ALLOWED_SCHOOL_HOSTS = {
    "www.hufs.ac.kr",
    "lib.hufs.ac.kr",
    "wis.hufs.ac.kr",
}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", ""}

SCHEDULE_HTML = """<div id="timeTableList"><ul>
<li><p class="list-date">03.02 ~ 03.02</p><p class="list-content">제1학기 개강</p></li>
<li><p class="list-date">06.15 ~ 06.21</p><p class="list-content">제1학기 기말시험</p></li>
</ul></div>"""
GENERAL_NOTICE_HTML = """<table><tbody><tr>
<td class="td-subject"><a href="/n/general-1"><strong>일반공지</strong></a></td>
<td class="td-date">2026.12.30</td></tr></tbody></table>"""
HAKSA_NOTICE_HTML = """<table><tbody><tr>
<td class="td-subject"><a href="/n/haksa-1"><strong>학사공지</strong></a></td>
<td class="td-date">2026.12.29</td></tr></tbody></table>"""
MAINTENANCE_HTML = "<html><body>점검 중입니다</body></html>"


# ===============================================================================
# 외부 네트워크 차단 (로컬 루프백만 허용)
# ===============================================================================

def _is_loopback(host):
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="ignore")
    return host in LOOPBACK_HOSTS


def install_loopback_only_guard(on_blocked):
    """127.0.0.1 / localhost 외의 모든 네트워크 연결을 차단한다."""
    orig_getaddrinfo = socket.getaddrinfo
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        if not _is_loopback(host):
            on_blocked(f"외부 DNS 조회 차단: {host}")
        return orig_getaddrinfo(host, port, *args, **kwargs)

    def guarded_connect(self, address):
        if isinstance(address, tuple) and address and not _is_loopback(address[0]):
            on_blocked(f"외부 네트워크 연결 차단: {address[0]}")
        return orig_connect(self, address)

    def guarded_connect_ex(self, address):
        if isinstance(address, tuple) and address and not _is_loopback(address[0]):
            on_blocked(f"외부 네트워크 연결 차단: {address[0]}")
        return orig_connect_ex(self, address)

    socket.getaddrinfo = guarded_getaddrinfo
    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex

    def restore():
        socket.getaddrinfo = orig_getaddrinfo
        socket.socket.connect = orig_connect
        socket.socket.connect_ex = orig_connect_ex

    return restore


# ===============================================================================
# 테스트용 API 서버 실행 진입점 (--serve)
# 운영 코드(index.py)에는 테스트용 분기를 두지 않고, 여기에서만 학교 주소와 시각을 바꾼다.
# ===============================================================================

def _run_api_server(port: int, school_url: str, clock_file: str) -> None:
    def _block(msg: str) -> None:
        raise RuntimeError(msg)

    install_loopback_only_guard(_block)

    import index
    import uvicorn

    school_base = school_url.rstrip("/")
    orig_session_request = requests.sessions.Session.request

    def redirected_request(self, method, url, *args, **kwargs):
        parsed = urlsplit(url)
        if parsed.hostname in ALLOWED_SCHOOL_HOSTS:
            rewritten = f"{school_base}/{parsed.hostname}{parsed.path}"
            if parsed.query:
                rewritten = f"{rewritten}?{parsed.query}"
            return orig_session_request(self, method, rewritten, *args, **kwargs)
        return orig_session_request(self, method, url, *args, **kwargs)

    requests.sessions.Session.request = redirected_request

    def _read_clock():
        with open(clock_file, "r", encoding="utf-8") as f:
            return json.load(f)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            current = datetime.fromisoformat(_read_clock()["now"])
            return current.astimezone(tz)

    real_time = time

    class ClockTimeProxy:
        def time(self):
            return float(_read_clock()["epoch"])

        def __getattr__(self, name):
            return getattr(real_time, name)

    index.datetime = FrozenDatetime
    index.time = ClockTimeProxy()

    uvicorn.run(index.app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", action="store_true", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--school-url", required=True)
    parser.add_argument("--clock-file", required=True)
    args = parser.parse_args()
    _run_api_server(args.port, args.school_url, args.clock_file)
    sys.exit(0)


# ===============================================================================
# HTML / WIS 페이로드 빌더
# ===============================================================================

def render_meal_cell(cell):
    """셀 정의를 실제 HUFS 학식·교수회관 HTML <td>로 만든다."""
    if cell is None:
        return '<td class="no-menu">등록된 메뉴가<br>없습니다.</td>'
    if isinstance(cell, str):
        return cell
    if len(cell) == 3:
        main_name, sides, price = cell
        side_lis = "".join(f"<li>{side}</li>" for side in sides)
        return (
            '<td class="menu"><ul>'
            f'<li><strong class="point">{main_name}</strong></li>'
            f"{side_lis}"
            '</ul><p class="calorie">900Kcal</p>'
            f'<p class="pay">{price}</p></td>'
        )
    name, price = cell
    return (
        '<td class="menu"><ul>'
        f'<li><strong class="point">{name}</strong></li>'
        '</ul><p class="calorie"></p>'
        f'<p class="pay">{price}</p></td>'
    )


def build_meal_table_html(dates, rows):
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


def wis_encoded(payload):
    return quote(json.dumps(payload, ensure_ascii=False))


def pick_by_extension(meal, target_date):
    """업데이트하지 않은 확장이 요일별로 학식을 고르는 방식(menus[요일 - 1])."""
    weekday = target_date.isoweekday()
    assert 1 <= weekday <= 6
    return meal["menus"][weekday - 1]


# ===============================================================================
# 가짜 학교 HTTP 서버
# ===============================================================================

class FakeSchoolServer:
    """로컬 HTTP 서버로 HUFS(www/lib/wis) 응답을 흉내 내고 요청을 기록한다."""

    def __init__(self):
        self._lock = threading.Lock()
        self.requests = []
        self.routes = {}
        self.stop_delays = threading.Event()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self.stop_delays.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def reset(self):
        self.stop_delays.set()
        self.stop_delays = threading.Event()
        with self._lock:
            self.requests.clear()
        self.routes = {
            "/www.hufs.ac.kr/hufs/11360/subview.do": SCHEDULE_HTML,
            "/www.hufs.ac.kr/hufs/11281/subview.do": GENERAL_NOTICE_HTML,
            "/www.hufs.ac.kr/hufs/11282/subview.do": HAKSA_NOTICE_HTML,
            "/www.hufs.ac.kr/cafeteria/hufs/1/getMenu.do": self._default_seoul_meals,
            "/www.hufs.ac.kr/cafeteria/hufs/2/getMenu.do": self._default_global_meals,
            "/lib.hufs.ac.kr/pyxis-api/1/seat-rooms": json.dumps({
                "success": True,
                "data": {"list": [{"name": "제1열람실", "available": 42}]},
            }),
            "/lib.hufs.ac.kr/pyxis-api/2/seat-rooms": json.dumps({
                "success": True,
                "data": {"list": [{"name": "글로벌열람실", "available": 18}]},
            }),
            "/wis.hufs.ac.kr/hufs": self._default_wis,
        }

    def _default_seoul_meals(self, req):
        dates = self._dates_from_form(req["form"])
        caf_id = req["form"].get("selCafId")
        if caf_id == "h102":
            return build_meal_table_html(dates, [("중식(11:00~13:30)", {}), ("석식(17:00~18:30)", {})])
        return build_meal_table_html(
            dates,
            [("중식", {date(2026, 12, 21): ("김치알밥", "4,500원")})],
        )

    def _default_global_meals(self, req):
        dates = self._dates_from_form(req["form"])
        return build_meal_table_html(
            dates,
            [("일품", {date(2026, 12, 21): ("돈까스", "5,000원")})],
        )

    def _default_wis(self, req):
        m_name = req["form"].get("mName")
        if m_name == "getDataLssnLista":
            return wis_encoded({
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
        if m_name == "process3_1a":
            return wis_encoded({
                "dataCount": 2,
                "data": [
                    {"hakkwaName1": "영어학과", "hakkwaCode1": "A4AB2"},
                    {"hakkwaName1": "컴퓨터공학부", "hakkwaCode1": "A4CE1"},
                ],
            })
        if m_name == "process4_1a":
            return wis_encoded({
                "dataCount": 2,
                "data": [
                    {"fieldName2": "전체", "fieldCode2": "3%"},
                    {"fieldName2": "인문과학", "fieldCode2": "31"},
                ],
            })
        if m_name == "process4_1b":
            return wis_encoded({
                "dataCount": 2,
                "data": [
                    {"fieldName2": "전체", "fieldCode2": "7%"},
                    {"fieldName2": "기초교양", "fieldCode2": "71"},
                ],
            })
        return (404, f"unknown mName: {m_name}")

    @staticmethod
    def _dates_from_form(form):
        year = int(form["selYear"])
        month = int(form["selMonth"])
        first_day = int(form["selWeekFirstDay"])
        last_day = int(form["selWeekLastDay"])
        last_of_month = calendar.monthrange(year, month)[1]
        if first_day < 1 or last_day > last_of_month or first_day > last_day:
            return []
        return [date(year, month, day) for day in range(first_day, last_day + 1)]

    def set_meal_handler(self, campus_path, rows_fn):
        """rows_fn(caf_id, year, month, dates, form) -> HTML str | (status, body) | 'drop' | rows list"""
        route = f"/www.hufs.ac.kr/cafeteria/hufs/{campus_path}/getMenu.do"

        def handler(req):
            form = req["form"]
            year = int(form["selYear"])
            month = int(form["selMonth"])
            dates = self._dates_from_form(form)
            caf_id = form.get("selCafId")
            result = rows_fn(caf_id, year, month, dates, form)
            if isinstance(result, (str, tuple)):
                return result
            return build_meal_table_html(dates, result)

        self.routes[route] = handler

    def get_recorded_requests(self):
        with self._lock:
            return list(self.requests)

    def _make_handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_GET(self):
                self._dispatch("GET")

            def do_POST(self):
                self._dispatch("POST")

            def _dispatch(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length).decode("utf-8") if length else ""
                form = {k: v[-1] for k, v in parse_qs(raw_body, keep_blank_values=True).items()}
                split = urlsplit(self.path)
                query = {k: v[-1] for k, v in parse_qs(split.query, keep_blank_values=True).items()}

                req_info = {
                    "method": method,
                    "path": split.path,
                    "query": query,
                    "form": form,
                    "headers": dict(self.headers.items()),
                }
                with outer._lock:
                    outer.requests.append(req_info)

                target = outer.routes.get(split.path)
                if target is None:
                    self._write_response(404, f"no route for {split.path}")
                    return

                result = target(req_info) if callable(target) else target
                if result == "drop":
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    self.connection.close()
                    return

                if isinstance(result, tuple):
                    status, body = result
                else:
                    status, body = 200, result
                self._write_response(status, body)

            def _write_response(self, status, body):
                payload = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except BrokenPipeError:
                    pass

        return Handler


# ===============================================================================
# 픽스처: 로컬 네트워크 가드 + 가짜 학교 서버 + 실제 uvicorn API 서버
# ===============================================================================

def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def block_external_network_in_pytest():
    """테스트 프로세스에서도 루프백 외 외부 네트워크 접근을 막는다."""
    restore = install_loopback_only_guard(lambda msg: pytest.fail(msg))
    try:
        yield
    finally:
        restore()


@pytest.fixture(scope="module")
def e2e_servers():
    school = FakeSchoolServer()
    school.reset()
    school.start()

    clock_dir = tempfile.mkdtemp(prefix="hufs_e2e_clock_")
    clock_file = os.path.join(clock_dir, "clock.json")
    clock_state = {"now": DEFAULT_NOW.isoformat(), "epoch": 1_700_000_000.0}
    with open(clock_file, "w", encoding="utf-8") as f:
        json.dump(clock_state, f)

    api_port = _pick_free_port()
    api_url = f"http://127.0.0.1:{api_port}"
    proc = subprocess.Popen(
        [
            sys.executable,
            os.path.abspath(__file__),
            "--serve",
            "--port",
            str(api_port),
            "--school-url",
            school.url,
            "--clock-file",
            clock_file,
        ],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    try:
        deadline = time.perf_counter() + 15.0
        ready = False
        while time.perf_counter() < deadline:
            if proc.poll() is not None:
                stderr = proc.stderr.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"uvicorn 서버가 일찍 종료되었습니다:\n{stderr}")
            try:
                res = requests.get(f"{api_url}/", timeout=0.5)
                if res.status_code == 200:
                    ready = True
                    break
            except requests.RequestException:
                time.sleep(0.05)
        if not ready:
            raise RuntimeError("uvicorn 서버가 제한 시간 안에 준비되지 않았습니다.")

        yield {"school": school, "api_url": api_url, "clock_file": clock_file, "clock_state": clock_state}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        if proc.stderr:
            proc.stderr.close()
        school.stop()
        try:
            os.remove(clock_file)
            os.rmdir(clock_dir)
        except OSError:
            pass


class E2EEnv:
    """각 스토리 테스트가 쓰는 실제 HTTP 클라이언트 + 가짜 학교 서버 + 시각 제어기."""

    def __init__(self, school: FakeSchoolServer, api_url: str, clock_file: str, clock_state: dict):
        self.school = school
        self.api_url = api_url
        self._clock_file = clock_file
        self._clock_state = clock_state

    def set_now(self, dt: datetime, expire_schedule_cache: bool = False):
        if expire_schedule_cache:
            self._clock_state["epoch"] += 24 * 60 * 60 + 60
        self._clock_state["now"] = dt.isoformat()
        tmp_path = f"{self._clock_file}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(self._clock_state, f)
        os.replace(tmp_path, self._clock_file)

    def get(self, path: str, **kwargs):
        kwargs.setdefault("timeout", 15)
        return requests.get(f"{self.api_url}{path}", **kwargs)

    def post(self, path: str, **kwargs):
        kwargs.setdefault("timeout", 15)
        return requests.post(f"{self.api_url}{path}", **kwargs)


@pytest.fixture
def env(e2e_servers):
    school = e2e_servers["school"]
    school.reset()
    helper = E2EEnv(
        school=school,
        api_url=e2e_servers["api_url"],
        clock_file=e2e_servers["clock_file"],
        clock_state=e2e_servers["clock_state"],
    )
    # 매 테스트마다 학사일정 24시간 메모리 캐시가 자연 만료되도록 시계를 하루 이상 전진시킨다
    helper.set_now(DEFAULT_NOW, expire_schedule_cache=True)
    return helper


# ===============================================================================
# S1. 이번 주 교수회관 석식이 평일마다 있다
# ===============================================================================

def test_s1_faculty_dinner_weekdays_only_no_lunch(env):
    # Given: 이번 주(2026-12-20~12-26) 교수회관에 중식과 평일(월~금) 석식이 모두 있다.
    faculty_lunch = {
        date(2026, 12, d): (f"교수중식_{d}", "7,000원")
        for d in range(21, 26)
    }
    faculty_dinner = {
        date(2026, 12, 21): ("치즈포크커틀릿(돈정육:국내산)", ["쌀밥", "미소장국", "깍두기"], "6,500원"),
        date(2026, 12, 22): ("맛쵸킹탕수육(돈정육:국내산)", ["해물볶음밥", "얼큰짬뽕국"], "6,500원"),
        date(2026, 12, 23): ("매콤소고기불고기(우정육:국내산유우)", ["잡곡밥", "배추된장국"], "6,500원"),
        date(2026, 12, 24): ("소고기콩나물밥(우정육:국내산유우)", ["미역국", "포기김치"], "6,500원"),
        date(2026, 12, 25): ("로제찜닭(닭다리,가슴살:국내산)", ["쌀밥", "단무지"], "6,500원"),
    }

    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [
                ("중식(11:00~13:30)", faculty_lunch),
                ("석식(17:00~18:30)", faculty_dinner),
            ]
        return [("중식", {date(2026, 12, 21): ("김치알밥", "4,500원")})]

    env.school.set_meal_handler("1", rows)

    # When: 서울 데이터를 실제 HTTP로 요청한다.
    res = env.get("/api/data")

    # Then: faculty_meals에 석식 한 줄이 월~토 6칸으로 날짜에 맞게 오고 중식은 없다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    body = res.json()
    assert len(body["faculty_meals"]) == 1
    dinner = body["faculty_meals"][0]
    assert dinner["time"] == "석식(17:00~18:30)"
    assert all("중식" not in row["time"] for row in body["faculty_meals"])
    assert dinner["menus"] == [
        {"name": "치즈포크커틀릿(돈정육:국내산)", "price": "6,500원"},
        {"name": "맛쵸킹탕수육(돈정육:국내산)", "price": "6,500원"},
        {"name": "매콤소고기불고기(우정육:국내산유우)", "price": "6,500원"},
        {"name": "소고기콩나물밥(우정육:국내산유우)", "price": "6,500원"},
        {"name": "로제찜닭(닭다리,가슴살:국내산)", "price": "6,500원"},
        EMPTY_MENU,
    ]


# ===============================================================================
# S2. 이번 주 석식이 수요일만 있다
# ===============================================================================

def test_s2_faculty_dinner_wednesday_only(env):
    # Given: 이번 주 교수회관 석식이 수요일(2026-12-23)만 있다.
    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [
                ("중식(11:00~13:30)", {}),
                ("석식(17:00~18:30)", {date(2026, 12, 23): ("수요석식특식", "6,500원")}),
            ]
        return [("중식", {date(2026, 12, 21): ("김치알밥", "4,500원")})]

    env.school.set_meal_handler("1", rows)

    # When: 서울 데이터를 요청한다.
    res = env.get("/api/data")

    # Then: 수요일 칸(인덱스 2)만 차 있고 나머지 5칸은 빈 값이다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    assert res.json()["faculty_meals"] == [{
        "time": "석식(17:00~18:30)",
        "menus": [
            EMPTY_MENU,
            EMPTY_MENU,
            {"name": "수요석식특식", "price": "6,500원"},
            EMPTY_MENU,
            EMPTY_MENU,
            EMPTY_MENU,
        ],
    }]


# ===============================================================================
# S3. 석식이 모두 비었다(공사 중)
# ===============================================================================

def test_s3_faculty_dinner_all_empty_under_construction(env):
    # Given: 공사 중이라 교수회관 중식·석식이 모두 비었다.
    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [("중식(11:00~13:30)", {}), ("석식(17:00~18:30)", {})]
        return [("중식", {date(2026, 12, 21): ("김치알밥", "4,500원")})]

    env.school.set_meal_handler("1", rows)

    # When: 서울 데이터를 요청한다.
    res = env.get("/api/data")

    # Then: faculty_meals는 []이고 나머지와 캐시 헤더는 평소와 같다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    body = res.json()
    assert body["faculty_meals"] == []
    assert body["schedule"] == {"first_start": "03.02", "first_end": "06.21"}
    assert len(body["notices"]) == 2
    assert body["meals"] == [{
        "time": "중식",
        "menus": [{"name": "김치알밥", "price": "4,500원"}, *([EMPTY_MENU] * 5)],
    }]


# ===============================================================================
# S4. 교수회관 요청만 실패한다(연결 실패, 5xx, 점검 페이지, 느린 응답)
# ===============================================================================

@pytest.mark.parametrize("failure_mode", [
    pytest.param("connection_error", id="connection-error"),
    pytest.param("http_500", id="http-500"),
    pytest.param("maintenance", id="maintenance-page"),
    pytest.param("slow_timeout", id="slow-timeout"),
])
def test_s4_faculty_failure_isolated(env, failure_mode):
    # Given: 교수회관(h102) 요청만 지정된 방식으로 실패하고 나머지는 정상이다.
    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            if failure_mode == "connection_error":
                return "drop"
            if failure_mode == "http_500":
                return (500, "Internal Server Error")
            if failure_mode == "maintenance":
                return MAINTENANCE_HTML
            if failure_mode == "slow_timeout":
                env.school.stop_delays.wait(timeout=7.0)
                return [("석식(17:00~18:30)", {date(2026, 12, 21): ("지연메뉴", "6,500원")})]
        return [("중식", {date(2026, 12, 21): ("김치알밥", "4,500원")})]

    env.school.set_meal_handler("1", rows)

    # When: 서울 데이터를 요청한다.
    started = time.perf_counter()
    res = env.get("/api/data")
    elapsed = time.perf_counter() - started

    # Then: faculty_meals는 []이고 학식, 공지, 학사일정, 캐시 헤더는 평소와 같다.
    # 느린 응답(7초)도 요청 제한 시간(5초)에서 끊겨 전체 응답이 7초까지 늘어나지 않는다.
    assert elapsed < 6.5
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    body = res.json()
    assert body["faculty_meals"] == []
    assert body["schedule"] == {"first_start": "03.02", "first_end": "06.21"}
    assert len(body["notices"]) == 2
    assert body["meals"] == [{
        "time": "중식",
        "menus": [{"name": "김치알밥", "price": "4,500원"}, *([EMPTY_MENU] * 5)],
    }]


# ===============================================================================
# S5. 학식 요청만 실패한다
# ===============================================================================

def test_s5_student_meals_failure_keeps_faculty_dinner(env):
    # Given: 학식(h101) 요청만 500으로 실패하고 교수회관(h102) 석식은 정상이다.
    def rows(caf_id, y, m, dates, form):
        if caf_id == "h101":
            return (500, "학생식당 오류")
        return [
            ("중식(11:00~13:30)", {}),
            ("석식(17:00~18:30)", {date(2026, 12, 23): ("교수석식메뉴", "6,500원")}),
        ]

    env.school.set_meal_handler("1", rows)

    # When: 서울 데이터를 요청한다.
    res = env.get("/api/data")

    # Then: meals는 [], Cache-Control은 no-store이고 교수회관 석식은 온다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == NO_STORE
    body = res.json()
    assert body["meals"] == []
    assert body["faculty_meals"] == [{
        "time": "석식(17:00~18:30)",
        "menus": [
            EMPTY_MENU,
            EMPTY_MENU,
            {"name": "교수석식메뉴", "price": "6,500원"},
            EMPTY_MENU,
            EMPTY_MENU,
            EMPTY_MENU,
        ],
    }]


# ===============================================================================
# S6. 한 주가 두 달에 걸친다(2026-12-27~2027-01-02)
# ===============================================================================

def test_s6_cross_month_week_dec31_and_jan1(env):
    # Given: 연말연시 주(2026-12-27~2027-01-02)에 학식과 교수회관 모두 12월과 1월 메뉴가 있다.
    student_daily = {
        date(2026, 12, 28): ("12월학식월", "4,500원"),
        date(2026, 12, 31): ("12월학식목", "5,000원"),
        date(2027, 1, 1): ("신정", ""),
        date(2027, 1, 2): ("1월학식토", "4,800원"),
    }
    faculty_daily = {
        date(2026, 12, 29): ("12월교수화", "6,500원"),
        date(2026, 12, 31): ("12월교수목", "6,500원"),
        date(2027, 1, 1): ("1월교수금", "6,500원"),
    }

    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [
                ("중식(11:00~13:30)", {date(2026, 12, 28): ("교수중식제외", "7,000원")}),
                ("석식(17:00~18:30)", faculty_daily),
            ]
        return [("중식", student_daily)]

    env.school.set_meal_handler("1", rows)

    expected_meals = [{
        "time": "중식",
        "menus": [
            {"name": "12월학식월", "price": "4,500원"},
            EMPTY_MENU,
            EMPTY_MENU,
            {"name": "12월학식목", "price": "5,000원"},
            {"name": "신정", "price": ""},
            {"name": "1월학식토", "price": "4,800원"},
        ],
    }]
    expected_faculty = [{
        "time": "석식(17:00~18:30)",
        "menus": [
            EMPTY_MENU,
            {"name": "12월교수화", "price": "6,500원"},
            EMPTY_MENU,
            {"name": "12월교수목", "price": "6,500원"},
            {"name": "1월교수금", "price": "6,500원"},
            EMPTY_MENU,
        ],
    }]

    # When: 12월 31일과 1월 1일에 각각 서울 데이터를 요청한다.
    results = []
    for dt in (
        datetime(2026, 12, 31, 12, 0, tzinfo=KST),
        datetime(2027, 1, 1, 12, 0, tzinfo=KST),
    ):
        env.set_now(dt)
        res = env.get("/api/data")
        assert res.status_code == 200
        assert res.headers["cache-control"] == DATA_CACHE
        results.append(res.json())

    # Then: 학식과 교수회관 모두 두 달의 메뉴가 맞는 요일에 있고 양일 결과가 같다.
    for body in results:
        assert body["meals"] == expected_meals
        assert body["faculty_meals"] == expected_faculty


# ===============================================================================
# S7. 글로벌캠퍼스 사용자다
# ===============================================================================

def test_s7_global_campus_no_faculty_field_and_no_h102_request(env):
    # Given: 글로벌캠퍼스 사용자다.
    # When: 글로벌 데이터를 요청한다.
    res = env.get("/api/global/data")

    # Then: faculty_meals 필드가 없고 교수회관(h102) 요청도 나가지 않는다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    body = res.json()
    assert "faculty_meals" not in body
    assert list(body) == ["schedule", "notices", "meals", "timestamp"]
    recorded = env.school.get_recorded_requests()
    assert all(req["form"].get("selCafId") != "h102" for req in recorded)
    assert any(req["form"].get("selCafId") == "h203" for req in recorded)


# ===============================================================================
# S8. 업데이트하지 않은 확장 사용자다
# ===============================================================================

def test_s8_unupdated_extension_picks_meals_by_weekday(env):
    # Given: 업데이트하지 않은 확장 사용자가 서울 데이터를 받는다(교수회관 석식도 함께 존재).
    student_daily = {
        date(2026, 12, 21): ("학식월", "4,100원"),
        date(2026, 12, 22): ("학식화", "4,200원"),
        date(2026, 12, 23): ("학식수", "4,300원"),
        date(2026, 12, 24): ("학식목", "4,400원"),
        date(2026, 12, 25): ("학식금", "4,500원"),
        date(2026, 12, 26): ("학식토", "4,600원"),
    }
    faculty_daily = {
        date(2026, 12, d): (f"교수석식_{d}", "6,500원")
        for d in range(21, 26)
    }

    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [("석식(17:00~18:30)", faculty_daily)]
        return [("중식(1)", student_daily)]

    env.school.set_meal_handler("1", rows)

    # When: 서울 데이터를 받아 meals를 요일로 고른다.
    res = env.get("/api/data")
    body = res.json()

    # Then: meals에 교수회관이 섞이지 않고 지금과 같은 학식만 요일별로 정확히 나온다.
    assert res.status_code == 200
    assert len(body["meals"]) == 1
    meal = body["meals"][0]
    assert meal["time"] == "중식(1)"
    for offset in range(6):
        target = date(2026, 12, 21 + offset)
        expected_name, expected_price = student_daily[target]
        picked = pick_by_extension(meal, target)
        assert picked == {"name": expected_name, "price": expected_price}
        assert "교수" not in picked["name"]


# ===============================================================================
# S9. 학식 표에 같은 식사 이름이 두 줄 있다
# ===============================================================================

@pytest.mark.parametrize("path, campus_path", [
    pytest.param("/api/data", "1", id="seoul"),
    pytest.param("/api/global/data", "2", id="global"),
])
def test_s9_duplicate_meal_names_in_single_table(env, path, campus_path):
    # Given: 학식 표에 같은 식사 이름("중식")이 두 줄 있다.
    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [("석식(17:00~18:30)", {})]
        return [
            ("중식", {date(2026, 12, 21): ("앞줄중식", "4,500원")}),
            ("석식", {date(2026, 12, 21): ("가운데석식", "5,000원")}),
            ("중식", {date(2026, 12, 21): ("뒷줄중식", "5,500원")}),
        ]

    env.school.set_meal_handler(campus_path, rows)

    # When: 데이터를 요청한다.
    res = env.get(path)

    # Then: 두 줄이 순서대로 모두 온다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    meals = res.json()["meals"]
    assert [m["time"] for m in meals] == ["중식", "석식", "중식"]
    assert meals[0]["menus"][0] == {"name": "앞줄중식", "price": "4,500원"}
    assert meals[1]["menus"][0] == {"name": "가운데석식", "price": "5,000원"}
    assert meals[2]["menus"][0] == {"name": "뒷줄중식", "price": "5,500원"}


# ===============================================================================
# S10. 일요일만 지난달인 주다(2027-01-31~02-06)
# ===============================================================================

@pytest.mark.parametrize("path, campus_path", [
    pytest.param("/api/data", "1", id="seoul"),
    pytest.param("/api/global/data", "2", id="global"),
])
def test_s10_sunday_only_prev_month_skips_prev_month_request(env, path, campus_path):
    # Given: 일요일(2027-01-31)만 지난달이고 월~토(2027-02-01~02-06)가 모두 2월인 주다.
    feb_daily = {
        date(2027, 2, day): (f"2월{day}일메뉴", f"{4000 + day * 100}원")
        for day in range(1, 7)
    }

    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [("석식(17:00~18:30)", {date(2027, 2, 3): ("2월교수석식", "6,500원")})]
        return [("중식", feb_daily)]

    env.school.set_meal_handler(campus_path, rows)

    # When: 일요일(1/31)과 화요일(2/2)에 각각 데이터를 요청한다.
    for dt in (
        datetime(2027, 1, 31, 12, 0, tzinfo=KST),
        datetime(2027, 2, 2, 12, 0, tzinfo=KST),
    ):
        env.school.requests.clear()
        env.set_now(dt)
        res = env.get(path)

        # Then: 지난달(1월) 요청 없이 월~토 6칸이 모두 온다.
        assert res.status_code == 200
        assert res.headers["cache-control"] == DATA_CACHE
        body = res.json()
        assert body["meals"] == [{
            "time": "중식",
            "menus": [
                {"name": f"2월{day}일메뉴", "price": f"{4000 + day * 100}원"}
                for day in range(1, 7)
            ],
        }]
        meal_reqs = [r for r in env.school.get_recorded_requests() if "getMenu.do" in r["path"]]
        assert meal_reqs
        assert all(r["form"]["selMonth"] == "02" for r in meal_reqs)
        assert all(r["form"]["selWeekFirstDay"] == "1" and r["form"]["selWeekLastDay"] == "6" for r in meal_reqs)


# ===============================================================================
# S11. 학식 표에 합쳐진 칸이나 이름 없는 줄이 있다
# ===============================================================================

@pytest.mark.parametrize("defect", [
    pytest.param("td_colspan", id="td-colspan"),
    pytest.param("td_rowspan", id="td-rowspan"),
    pytest.param("th_rowspan", id="th-rowspan"),
    pytest.param("header_colspan", id="header-colspan"),
    pytest.param("missing_th", id="missing-th"),
    pytest.param("blank_th", id="blank-th"),
])
def test_s11_merged_cells_or_missing_th_fails(env, defect):
    # Given: 학식 표에 colspan/rowspan > 1 합쳐진 칸이나 식사 이름(th)이 없는/빈 줄이 있다.
    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [("석식(17:00~18:30)", {})]
        header_cols = "".join(
            f'<th scope="col"><span class="date" id="date_{d.isoformat()}">{d.strftime("%m/%d")}</span></th>'
            for d in dates
        )
        tds = "".join('<td class="no-menu">등록된 메뉴가<br>없습니다.</td>' for _ in dates)
        if defect == "td_colspan":
            bad_tds = '<td colspan="2" class="no-menu">등록된 메뉴가<br>없습니다.</td>' + "".join(
                '<td class="no-menu">등록된 메뉴가<br>없습니다.</td>' for _ in dates[1:]
            )
            return f"<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{bad_tds}</tr></tbody></table>"
        if defect == "td_rowspan":
            bad_tds = '<td rowspan="2" class="no-menu">등록된 메뉴가<br>없습니다.</td>' + "".join(
                '<td class="no-menu">등록된 메뉴가<br>없습니다.</td>' for _ in dates[1:]
            )
            return f"<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{bad_tds}</tr></tbody></table>"
        if defect == "th_rowspan":
            return f'<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th rowspan="2">중식</th>{tds}</tr></tbody></table>'
        if defect == "header_colspan":
            return f'<table><thead><tr><th colspan="2">요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{tds}</tr></tbody></table>'
        if defect == "missing_th":
            return f"<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{tds}</tr><tr>{tds}</tr></tbody></table>"
        if defect == "blank_th":
            return f"<table><thead><tr><th>요일/메뉴</th>{header_cols}</tr></thead><tbody><tr><th>중식</th>{tds}</tr><tr><th> </th>{tds}</tr></tbody></table>"
        raise ValueError(defect)

    env.school.set_meal_handler("1", rows)

    # When: 데이터를 요청한다.
    res = env.get("/api/data")

    # Then: meals는 [], Cache-Control은 no-store다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == NO_STORE
    assert res.json()["meals"] == []


# ===============================================================================
# S12. 학교가 모두 정상일 때 앱이 쓰는 다른 경로들이 지금과 같다
# ===============================================================================

def test_s12_other_routes_unchanged(env):
    # Given: 학교 서버가 모두 정상이다.
    # When: 공지, 도서관(서울·글로벌), 시간표, 학과 목록을 차례로 요청한다.
    notices_res = env.get("/api/app-notices")
    lib_seoul_res = env.get("/api/library", params={"campus": "SEOUL"})
    lib_global_res = env.get("/api/library", params={"campus": "GLOBAL"})
    timetable_res = env.post(
        "/api/timetable",
        json={
            "year": "2026",
            "semester": "1",
            "campus": "H1",
            "dept_code": "A4AB2",
            "keyword": "",
            "gubun": "1",
            "professor": "",
            "days": {},
            "times": {},
        },
    )
    depts_res = env.get(
        "/api/timetable/depts",
        params={"year": "2027", "semester": "1", "campus": "H1"},
    )

    # Then: 공지, 도서관, 시간표, 학과 목록이 모두 기존과 같은 모양과 헤더로 온다.
    assert notices_res.status_code == 200
    assert notices_res.headers["cache-control"] == "public, max-age=0, s-maxage=86400"
    notice_ids = [n["id"] for n in notices_res.json()]
    assert notice_ids == sorted(notice_ids, reverse=True)

    assert lib_seoul_res.status_code == 200
    assert lib_seoul_res.headers["cache-control"] == "s-maxage=60, stale-while-revalidate=60"
    assert lib_seoul_res.json() == {
        "success": True,
        "data": {"list": [{"name": "제1열람실", "available": 42}]},
        "campus": "SEOUL",
    }

    assert lib_global_res.status_code == 200
    assert lib_global_res.headers["cache-control"] == "s-maxage=60, stale-while-revalidate=60"
    assert lib_global_res.json() == {
        "success": True,
        "data": {"list": [{"name": "글로벌열람실", "available": 18}]},
        "campus": "GLOBAL",
    }

    assert timetable_res.status_code == 200
    assert timetable_res.json() == [{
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

    assert depts_res.status_code == 200
    assert depts_res.headers["cache-control"] == "public, max-age=0, s-maxage=86400, stale-while-revalidate=86400"
    assert depts_res.json() == {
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


# ===============================================================================
# S13 (추가). 교수회관 표에 중식만 있고 석식 행 자체가 없다
# ===============================================================================

def test_s13_faculty_table_without_dinner_row(env):
    # Given: 교수회관 표에 중식 행만 있고 석식 행이 없다.
    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [("중식(11:00~13:30)", {date(2026, 12, 21): ("교수중식만", "7,000원")})]
        return [("중식", {date(2026, 12, 21): ("김치알밥", "4,500원")})]

    env.school.set_meal_handler("1", rows)

    # When: 서울 데이터를 요청한다.
    res = env.get("/api/data")

    # Then: faculty_meals는 []이고 나머지와 캐시 헤더는 평소와 같다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    body = res.json()
    assert body["faculty_meals"] == []
    assert body["meals"][0]["menus"][0] == {"name": "김치알밥", "price": "4,500원"}


# ===============================================================================
# S14 (추가). 두 달에 걸친 주에서 같은 식사 이름 두 줄을 나온 순서대로 맞춘다
# ===============================================================================

def test_s14_duplicate_meal_names_across_months_matched_by_order(env):
    # Given: 두 달에 걸친 주(2026-12-27~2027-01-02)에 12월·1월 모두 "중식" 행이 두 줄씩 있다.
    env.set_now(datetime(2026, 12, 30, 12, 0, tzinfo=KST))

    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            return [("석식(17:00~18:30)", {})]
        if (y, m) == (2026, 12):
            return [
                ("중식", {date(2026, 12, 28): ("12월1번중식", "4,500원")}),
                ("중식", {date(2026, 12, 28): ("12월2번중식", "5,500원")}),
            ]
        return [
            ("중식", {date(2027, 1, 1): ("1월1번중식", "4,500원")}),
            ("중식", {date(2027, 1, 1): ("1월2번중식", "5,500원")}),
        ]

    env.school.set_meal_handler("1", rows)

    # When: 서울 데이터를 요청한다.
    res = env.get("/api/data")

    # Then: 같은 이름끼리 나온 순서대로 두 달 메뉴가 각 줄에 합쳐져 온다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    meals = res.json()["meals"]
    assert [m["time"] for m in meals] == ["중식", "중식"]
    assert meals[0]["menus"][0] == {"name": "12월1번중식", "price": "4,500원"}
    assert meals[0]["menus"][4] == {"name": "1월1번중식", "price": "4,500원"}
    assert meals[1]["menus"][0] == {"name": "12월2번중식", "price": "5,500원"}
    assert meals[1]["menus"][4] == {"name": "1월2번중식", "price": "5,500원"}


# ===============================================================================
# S15 (추가). 교수회관 크롤링이 다른 크롤링과 동시에 실행된다
# ===============================================================================

def test_s15_faculty_crawled_concurrently_with_other_pages(env):
    # Given: 학사일정·공지 2종·학식·교수회관 5개 요청이 모두 동시에 도착해야 응답이 열린다.
    barrier = threading.Barrier(5, timeout=4.0)

    def wrap(static_body):
        def handler(req):
            barrier.wait()
            return static_body
        return handler

    env.school.routes["/www.hufs.ac.kr/hufs/11360/subview.do"] = wrap(SCHEDULE_HTML)
    env.school.routes["/www.hufs.ac.kr/hufs/11281/subview.do"] = wrap(GENERAL_NOTICE_HTML)
    env.school.routes["/www.hufs.ac.kr/hufs/11282/subview.do"] = wrap(HAKSA_NOTICE_HTML)

    def meal_rows(caf_id, y, m, dates, form):
        barrier.wait()
        if caf_id == "h102":
            return [("석식(17:00~18:30)", {date(2026, 12, 23): ("동시석식", "6,500원")})]
        return [("중식", {date(2026, 12, 21): ("동시학식", "4,500원")})]

    env.school.set_meal_handler("1", meal_rows)

    # When: 서울 데이터를 요청한다.
    res = env.get("/api/data")

    # Then: 5개 요청이 동시에 실행되어 모두 정상 응답한다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    body = res.json()
    assert body["meals"][0]["menus"][0] == {"name": "동시학식", "price": "4,500원"}
    assert body["faculty_meals"][0]["menus"][2] == {"name": "동시석식", "price": "6,500원"}


# ===============================================================================
# S16 (추가). 두 달에 걸친 주에서 교수회관 한쪽 달만 실패한다
# ===============================================================================

def test_s16_faculty_partial_cross_month_failure_isolated(env):
    # Given: 두 달에 걸친 주(2026-12-27~2027-01-02)에서 교수회관 1월 요청만 500으로 실패한다.
    env.set_now(datetime(2026, 12, 30, 12, 0, tzinfo=KST))

    def rows(caf_id, y, m, dates, form):
        if caf_id == "h102":
            if (y, m) == (2027, 1):
                return (500, "교수회관 1월 오류")
            return [("석식(17:00~18:30)", {date(2026, 12, 28): ("12월교수석식", "6,500원")})]
        return [("중식", {date(2026, 12, 28): ("12월학식", "4,500원"), date(2027, 1, 1): ("신정", "")})]

    env.school.set_meal_handler("1", rows)

    # When: 서울 데이터를 요청한다.
    res = env.get("/api/data")

    # Then: 반쪽 식단을 내지 않고 faculty_meals는 []이며 학식·공지·학사일정·캐시 헤더는 정상이다.
    assert res.status_code == 200
    assert res.headers["cache-control"] == DATA_CACHE
    body = res.json()
    assert body["faculty_meals"] == []
    assert body["meals"][0]["menus"][0] == {"name": "12월학식", "price": "4,500원"}
    assert body["meals"][0]["menus"][4] == {"name": "신정", "price": ""}
