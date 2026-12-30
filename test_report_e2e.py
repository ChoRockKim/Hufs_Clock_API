# -*- coding: utf-8 -*-
"""일일 리포트 e2e 테스트.

실제 API 서버(uvicorn)를 별도 프로세스로 띄우고, 로컬 가짜 GA·Slack 서버를 붙여 /api/cron/daily-report 를
진짜 HTTP로 부른다. 외부 네트워크는 차단되므로 실제 Slack으로는 아무것도 나가지 않는다.

스토리보드:
| 번호 | Given | When | Then |
|---|---|---|---|
| R1 | GA와 Slack이 정상이다 | 23시에 cron이 부른다 | 오늘 리포트가 한 번 가고 캠퍼스·바로가기도 들어 있다 |
| R2 | GA 필수 조회가 한 번 시간 초과·연결 끊김·503·429가 난다 | cron이 부른다 | 다시 시도해서 온전한 리포트가 한 번 간다 |
| R3 | 캠퍼스 조회만 계속 시간 초과다 (12/30 장애) | cron이 부른다 | 캠퍼스만 빠진 리포트가 간다 |
| R4 | GA 필수 조회가 계속 시간 초과다 | cron이 부른다 | 3번 시도 후 502이고 Slack에는 안 간다 |
| R5 | GA가 권한 없음(403)을 준다 | cron이 부른다 | 다시 시도하지 않고 502이며 Slack에는 안 간다 |
| R6 | 23시 전송이 실패했다 | 자정을 넘겨 다시 부른다 | 전날 날짜의 리포트가 간다 |
| R7 | Slack이 오류를 준다 | cron이 부른다 | 502이고 중복 전송을 막으려고 한 번만 보낸다 |
| R8 | 인증값이 틀렸다 | 누가 부른다 | 401이고 GA·Slack 요청이 없다 |
| R9 | GA 토큰 발급이 거절된다 | cron이 부른다 | 502이고 Slack에는 안 간다 |

실행: uv run pytest test_report_e2e.py
"""
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import requests

TIMEOUT = 0.5


def _serve(port, fake_url, clock_file):
    from test_e2e import install_loopback_only_guard

    def block(msg):
        raise RuntimeError(msg)

    install_loopback_only_guard(block)
    import uvicorn

    import daily_report
    import index

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            with open(clock_file, encoding="utf-8") as f:
                return datetime.fromisoformat(f.read()).astimezone(tz)

    daily_report.datetime = FrozenDatetime
    daily_report.GA_DATA_API = fake_url + "/ga/{pid}"
    daily_report.GA_TIMEOUT = TIMEOUT
    daily_report.GA_RETRY_WAIT = 0.01
    uvicorn.run(index.app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    _serve(int(sys.argv[1]), sys.argv[2], sys.argv[3])
    sys.exit(0)


import pytest  # noqa: E402

from test_e2e import _pick_free_port  # noqa: E402


def kind_of(body):
    """GA 요청 본문으로 어떤 조회인지 구분한다."""
    dims = [d["name"] for d in body.get("dimensions", [])]
    if not dims:
        return "overview"
    if dims == ["date"]:
        return "daily"
    if dims == ["eventName"]:
        return "events" if "name" in body["dateRanges"][0] else "week_ago"
    return dims[0].split(":")[1]


def ga_rows(kind, body):
    names = [r.get("name") for r in body["dateRanges"]]

    def row(dims, *metrics):
        return {"dimensionValues": [{"value": d} for d in dims], "metricValues": [{"value": str(m)} for m in metrics]}

    if kind == "overview":
        return ["dateRange"], [row([n], 120, 600) for n in names]
    if kind == "events":
        return ["eventName", "dateRange"], [row(["meal_open", n], 60) for n in names]
    if kind == "daily":
        return ["date"], [row([body["dateRanges"][0]["endDate"].replace("-", "")], 120)]
    if kind == "week_ago":
        return ["eventName"], [row(["newtab_open"], 110)]
    if kind == "campus":
        return ["customEvent:campus"], [row(["SEOUL"], 80), row(["GLOBAL"], 40)]
    return ["customEvent:link_name"], [row(["e-Class"], 50)]


class Fake:
    def __init__(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                path = urlsplit(self.path).path
                if path == "/token":
                    return self.reply(*fake.token)
                if path == "/slack":
                    fake.slack.append(json.loads(raw))
                    return self.reply(fake.slack_status, {})
                body = json.loads(raw)
                kind = kind_of(body)
                fake.ga.append((kind, body))
                plan = fake.failures.get(kind, [])
                failure = plan.pop(0) if isinstance(plan, list) and plan else plan if isinstance(plan, (str, int)) else None
                if failure == "timeout":
                    time.sleep(TIMEOUT * 2)
                    return None
                if failure == "drop":
                    self.close_connection = True
                    return None
                if failure:
                    return self.reply(failure, {"error": "x"})
                dims, rows = ga_rows(kind, body)
                self.reply(200, {"dimensionHeaders": [{"name": d} for d in dims], "rows": rows})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.reset()

    def reset(self):
        self.ga, self.slack, self.failures, self.slack_status = [], [], {}, 200
        self.token = (200, {"access_token": "t", "expires_in": 3600, "token_type": "Bearer"})

    def count(self, kind):
        return sum(k == kind for k, _ in self.ga)


@pytest.fixture(scope="module")
def servers(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("report")
    fake = Fake()
    key = subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
                         capture_output=True, text=True, check=True).stdout
    clock = tmp / "clock"
    clock.write_text("2026-12-30T23:00:00+09:00")
    port = _pick_free_port()
    process = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), str(port), fake.url, str(clock)],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        env={**os.environ, "CRON_SECRET": "test", "GA_PROPERTY_ID": "1", "SLACK_WEBHOOK_URL": fake.url + "/slack",
             "GA_SERVICE_ACCOUNT_KEY": json.dumps({"client_email": "a@example.com", "token_uri": fake.url + "/token",
                                                    "private_key": key})},
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            requests.get(base + "/", timeout=1)
            break
        except requests.ConnectionError:
            time.sleep(0.1)
    yield fake, clock, base
    process.terminate()
    process.wait(timeout=10)
    fake.server.shutdown()


@pytest.fixture
def env(servers):
    fake, clock, base = servers
    fake.reset()
    clock.write_text("2026-12-30T23:00:00+09:00")
    return fake, clock, lambda secret="test": requests.get(
        base + "/api/cron/daily-report", headers={"Authorization": f"Bearer {secret}"}, timeout=30)


def text_of(message):
    return json.dumps(message, ensure_ascii=False)


def assert_full_report(fake):
    assert len(fake.slack) == 1
    text = text_of(fake.slack[0])
    for part in ("12/30 (수)", "오늘 *120명*", "학식 보기", "서울 67%", "e-Class"):
        assert part in text


def test_r1_normal(env):
    fake, _, cron = env
    res = cron()
    assert (res.status_code, res.json()) == (200, {"date": "2026-12-30", "users_today": 120})
    assert_full_report(fake)
    assert len(fake.ga) == 6


@pytest.mark.parametrize("kind", ["overview", "events", "daily", "week_ago"])
@pytest.mark.parametrize("failure", ["timeout", "drop", 503, 429])
def test_r2_required_query_recovers(env, kind, failure):
    fake, _, cron = env
    fake.failures[kind] = [failure]
    assert cron().status_code == 200
    assert_full_report(fake)
    assert fake.count(kind) == 2


@pytest.mark.parametrize("kind, missing, kept", [("campus", "캠퍼스", "e-Class"), ("link_name", "인기 바로가기", "서울 67%")])
@pytest.mark.parametrize("failure", ["timeout", "drop", 503, 400])
def test_r3_optional_query_failure_is_skipped(env, kind, missing, kept, failure):
    fake, _, cron = env
    fake.failures[kind] = failure
    assert cron().status_code == 200
    assert len(fake.slack) == 1
    text = text_of(fake.slack[0])
    assert missing not in text
    assert kept in text and "오늘 *120명*" in text
    assert fake.count(kind) == (1 if failure == 400 else 2)


def test_r4_required_query_keeps_failing(env):
    fake, _, cron = env
    fake.failures["overview"] = "timeout"
    assert cron().status_code == 502
    assert fake.count("overview") == 3
    assert fake.slack == []


def test_r5_forbidden_is_not_retried(env):
    fake, _, cron = env
    fake.failures["overview"] = 403
    assert cron().status_code == 502
    assert fake.count("overview") == 1
    assert fake.slack == []


@pytest.mark.parametrize("now, expected", [
    ("2026-12-31T00:20:00+09:00", "2026-12-30"),
    ("2026-12-31T11:59:00+09:00", "2026-12-30"),
    ("2026-12-31T12:00:00+09:00", "2026-12-31"),
    ("2027-01-01T00:20:00+09:00", "2026-12-31"),
])
def test_r6_rerun_after_midnight_reports_previous_day(env, now, expected):
    fake, clock, cron = env
    clock.write_text(now)
    assert cron().json()["date"] == expected
    overview = next(body for kind, body in fake.ga if kind == "overview")
    assert {r["endDate"] for r in overview["dateRanges"]} == {expected}
    assert f"{int(expected[5:7])}/{int(expected[8:])} (" in fake.slack[0]["text"]


def test_r7_slack_error_is_not_resent(env):
    fake, _, cron = env
    fake.slack_status = 500
    res = cron()
    assert res.status_code == 502
    assert fake.server.server_address[0] not in res.text  # 웹훅 주소가 응답에 새지 않는다
    assert len(fake.slack) == 1


def test_r8_wrong_secret(env):
    fake, _, cron = env
    assert cron("wrong").status_code == 401
    assert fake.ga == [] and fake.slack == []


def test_r9_token_rejected(env):
    fake, _, cron = env
    fake.token = (400, {"error": "invalid_grant"})
    assert cron().status_code == 502
    assert fake.ga == [] and fake.slack == []
