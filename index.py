# -*- coding: utf-8 -*- 
import os
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, Query, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
import calendar
import requests
from bs4 import BeautifulSoup
from datetime import date, datetime, timedelta, timezone
from typing import List, Dict, Any, Union
from pydantic import BaseModel
import json
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from urllib.parse import unquote
from typing import Dict, Optional, List, Tuple

load_dotenv()

# ===============================================================================
# 1. 기본 설정 (FastAPI 앱, 미들웨어, 상수)
# ===============================================================================

app = FastAPI()

# CORS(Cross-Origin Resource Sharing) 미들웨어 설정
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 기상청 API 키
OPENWEATHER_API_KEY = os.getenv('WEATHER_SERVICE_KEY')

# 캠퍼스별 좌표
CAMPUS_AXIS = {
    'SEOUL' : {'nx' : 61, 'ny' : 127},
    'GLOBAL' : {'nx' : 65, 'ny' : 122}
}

# 캠퍼스 별 도서관 요청 param
LIBRARY_CONFIG = {
    'SEOUL' : {
        'api_path' : '1',
        'branch_group_id' : '1'
    },
    'GLOBAL' : {
        'api_path' : '2',
        'branch_group_id' : '2'
    }
}

# 요청시간 계산 함수 (초단기실황용)
def get_base_time():
    # 한국 시간대 설정
    kst = timezone(timedelta(hours=9))
    now = datetime.now(kst)
    
    current_hour = now.hour
    current_minute = now.minute
    
    # 현재 분이 10분 미만이면 1시간 전 데이터 사용
    # 예: 08:05 → 08:10 이전 → 07:00 데이터
    # 예: 08:15 → 08:10 이후 → 08:00 데이터
    if current_minute < 10:
        # 1시간 전으로 이동
        base_time_dt = now - timedelta(hours=1)
    else:
        # 현재 시간 사용
        base_time_dt = now
    
    base_date = base_time_dt.strftime('%Y%m%d')
    base_time = base_time_dt.strftime('%H00')
    
    return base_date, base_time

# 단기예보용 base_time 계산 함수
def get_forecast_base_time():
    """단기예보 발표시각 계산 (0200, 0500, 0800, 1100, 1400, 1700, 2000, 2300)"""
    kst = timezone(timedelta(hours=9))
    now = datetime.now(kst)
    
    # 단기예보 발표시각 (1일 8회)
    base_times = [2, 5, 8, 11, 14, 17, 20, 23]
    current_hour = now.hour
    current_minute = now.minute
    
    base_hour = None
    
    # 역순으로 확인하여 가장 최근의 사용 가능한 base_time 찾기
    for bt in reversed(base_times):
        # 현재 시간이 base_time:10 이후인지 확인
        if current_hour > bt or (current_hour == bt and current_minute >= 10):
            base_hour = bt
            break
    
    # 현재 시간이 02:10 이전이면 전날 23:00 사용
    if base_hour is None:
        yesterday = now - timedelta(days=1)
        base_date = yesterday.strftime('%Y%m%d')
        base_time = "2300"
    else:
        base_date = now.strftime('%Y%m%d')
        base_time = f"{base_hour:02d}00"
    
    return base_date, base_time

# 시간표 파라미터 규격 설정

# 1. 리액트에서 받을 데이터 규격 정의
class SearchRequest(BaseModel):
    year: Union[str, int]
    semester: Union[str, int]
    campus: str
    dept_code: str
    keyword: str = ""
    gubun: str
    professor: str = ""
    # P/F 과목 필터: '%' = 전체(기본), '1' = P/F 과목만
    pf: str = "%"
    # 요일(d1~d6)과 교시(t1~t12) 중 선택된 것만 담긴 딕셔너리
    # 예: {"d1": "Y", "t3": "Y"}
    days: Optional[Dict[str, str]] = None
    times: Optional[Dict[str, str]] = None


HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Referer': 'https://www.hufs.ac.kr/hufs/11318/subview.do',
    'X-Requested-With': 'XMLHttpRequest',
    'Origin': 'https://www.hufs.ac.kr'
}
HUFS_DOMAIN = "https://www.hufs.ac.kr"

# 응답 캐시 정책. s-maxage 는 CDN 에만 적용되고, max-age=0 으로 브라우저가 오래 들고 있지 않게 한다.
CACHE_APP_NOTICES = "public, max-age=0, s-maxage=86400"  # 새로 배포하면 CDN 캐시가 비워진다
CACHE_DATA = "public, max-age=0, s-maxage=1800, stale-while-revalidate=1800"
CACHE_WEATHER = "public, max-age=0, s-maxage=600, stale-while-revalidate=600"
CACHE_LIBRARY = "s-maxage=60, stale-while-revalidate=60"
CACHE_TIMETABLE_DEPTS = "public, max-age=0, s-maxage=86400, stale-while-revalidate=86400"
CACHE_TIMETABLE_DEPTS_EMPTY = "public, max-age=0, s-maxage=3600, stale-while-revalidate=3600"
NO_STORE = "no-store"  # 실패한 응답

# 학사일정은 거의 바뀌지 않으므로 인스턴스 메모리에 하루 보관한다.
SCHEDULE_TTL_SECONDS = 24 * 60 * 60
_schedule_cache: Dict[str, Any] = {"value": None, "expires_at": 0.0}
_schedule_lock = threading.Lock()
_schedule_inflight: Optional[Future] = None  # 지금 진행 중인 크롤링. 동시에 온 요청은 이 결과를 함께 쓴다

# ===============================================================================
# 2. 크롤링 함수
# 실패하면 None 을 돌려준다. 페이지는 왔지만 읽을 내용이 하나도 없는 경우(점검·오류 페이지)도 실패다.
# 방학처럼 학식이 없는 주는 식사 행의 menus 가 빈 값 6칸으로 오며, 이것은 정상이다.
# ===============================================================================

def get_schedule() -> Optional[Dict[str, str]]:
    """보관해 둔 학사일정을 돌려주고, 없거나 하루가 지났으면 새로 크롤링합니다."""
    global _schedule_inflight
    with _schedule_lock:
        if _schedule_cache["value"] and time.time() < _schedule_cache["expires_at"]:
            return dict(_schedule_cache["value"])
        inflight = _schedule_inflight
        is_owner = inflight is None
        if is_owner:
            inflight = _schedule_inflight = Future()

    if not is_owner:
        schedule = inflight.result()
        return dict(schedule) if schedule else None

    schedule = None
    try:
        schedule = crawl_schedule()
    finally:
        # 실패(None)하면 보관하지 않고 다음 요청에서 다시 시도한다
        with _schedule_lock:
            if schedule:
                _schedule_cache["value"] = dict(schedule)
                _schedule_cache["expires_at"] = time.time() + SCHEDULE_TTL_SECONDS
            _schedule_inflight = None
        inflight.set_result(schedule)
    return schedule

def crawl_schedule() -> Optional[Dict[str, str]]:
    """HUFS 웹사이트에서 학사일정을 크롤링합니다."""
    try:
        # 학사일정 페이지 URL로 직접 접속하도록 수정
        schedule_url = f"{HUFS_DOMAIN}/hufs/11360/subview.do"
        schedule_response = requests.get(schedule_url, headers=HEADERS, timeout=5)
        schedule_response.raise_for_status()
        
        schedule_soup = BeautifulSoup(schedule_response.text, 'html.parser')
        
        # 이전에 수정한 내용(콘텐츠 영역 선택자)이 반영된 부분
        content_wrap = schedule_soup.find('div', id='timeTableList')
        if not content_wrap:
            raise ValueError("학사일정 콘텐츠 영역을 찾을 수 없습니다.")
        
        schedule_dates = _extract_schedule_dates(content_wrap.find_all('li'))
        if not schedule_dates:
            raise ValueError("학사일정 날짜를 하나도 찾을 수 없습니다.")
        return schedule_dates

    except Exception as e:
        print("Error crawling schedule:", str(e))
        return None

def _extract_schedule_dates(items: List[Any]) -> Dict[str, str]:
    """학사일정 HTML 리스트에서 주요 일정(개강, 종강)의 날짜를 추출합니다."""
    schedule_dates = {}
    for item in items:
        date_elems = item.find_all('p', class_='list-date')
        event_elems = item.find_all('p', class_='list-content')
        for date, event in zip(date_elems, event_elems):
            date_text = date.get_text(strip=True)
            event_str = event.get_text(strip=True)
            
            date_parts = [d.strip() for d in date_text.split('~')]
            first_date = date_parts[0]
            last_date = date_parts[-1]
            
            if '제1학기' in event_str and ('개강' in event_str or '학기개시일' in event_str): 
                schedule_dates['first_start'] = first_date
            elif '제1학기 기말시험' in event_str: 
                schedule_dates['first_end'] = last_date
            elif '제2학기' in event_str and ('개강' in event_str or '학기개시일' in event_str): 
                schedule_dates['second_start'] = first_date
            elif '제2학기 기말시험' in event_str:
                schedule_dates['second_end'] = last_date
    return schedule_dates

def crawl_notices(url: str) -> Optional[List[Dict[str, str]]]:
    """HUFS 웹사이트에서 일반 또는 학사 공지사항을 크롤링합니다."""
    try:
        response = requests.get(url, headers=HEADERS, timeout=5)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, 'html.parser')
        notice_rows = soup.select("tbody tr:not(.notice)")
        
        notices = []
        for row in notice_rows[:10]:
            title_td = row.find('td', class_='td-subject')
            date_td = row.find('td', class_='td-date')
            if not (title_td and date_td and title_td.find('a')): continue

            a_tag = title_td.find('a')
            link = a_tag['href']
            date = date_td.get_text(strip=True)

            # <strong> 태그에서 제목 추출
            strong_tag = a_tag.find('strong')
            title = strong_tag.get_text(strip=True) if strong_tag else a_tag.get_text(strip=True)

            # "new" 클래스를 가진 <span> 태그 확인 후 " (NEW)" 추가
            if a_tag.find('span', class_='new'):
                title += " (NEW)"
            
            notices.append({'date': date, 'title': title, 'link': HUFS_DOMAIN + link})
        # 공지 게시판이 비어 있을 일은 없으므로, 하나도 못 읽었으면 점검·오류 페이지로 본다
        if not notices:
            raise ValueError("공지사항 목록을 찾을 수 없습니다.")
        return notices
    except Exception as e:
        print("Error crawling notices from", url, ":", str(e))
        return None

MEAL_DATE_ID_RE = re.compile(r"^date_(\d{4}-\d{2}-\d{2})$")


def _meal_week_segments(today: date) -> List[Tuple[date, date]]:
    """일요일 시작 주간을 달별로 나눕니다. 한 달 안이거나 일요일만 지난달이면 1개, 그 외 두 달에 걸치면 2개입니다."""
    start_of_week = today - timedelta(days=(today.weekday() + 1) % 7)
    end_of_week = start_of_week + timedelta(days=6)
    if (start_of_week.year, start_of_week.month) == (end_of_week.year, end_of_week.month):
        return [(start_of_week, end_of_week)]
    first_month_last = calendar.monthrange(start_of_week.year, start_of_week.month)[1]
    first_month_end = date(start_of_week.year, start_of_week.month, first_month_last)
    second_month_start = date(end_of_week.year, end_of_week.month, 1)
    if first_month_end == start_of_week:
        return [(second_month_start, end_of_week)]
    return [
        (start_of_week, first_month_end),
        (second_month_start, end_of_week),
    ]


def _has_merged_cell(table: Any) -> bool:
    """표에 colspan이나 rowspan이 1보다 큰 칸이 있는지 확인합니다."""
    for cell in table.find_all(["th", "td"]):
        for attr in ("colspan", "rowspan"):
            raw = cell.get(attr)
            if raw is None:
                continue
            text = str(raw).strip()
            if not text:
                continue
            try:
                span = int(text)
            except ValueError:
                return True
            if span != 1:
                return True
    return False


def _extract_meal_cell(td: Any, campus_path: str, meal_time: str) -> Dict[str, str]:
    """학식 표의 한 칸(td)에서 메뉴 이름과 가격을 추출합니다."""
    pay_tag = td.find('p', class_='pay')
    menu_name = ""

    # 글로벌캠퍼스 '이벤트 데이' 특별 처리
    event_day_tag = td.select_one('ul > li:nth-child(1) > strong.point')
    if campus_path == "2" and event_day_tag and "** 이벤트 데이 **" in event_day_tag.get_text(strip=True):
        # 이벤트 데이는 두 번째 li에 strong 태그 없이 메뉴가 있음
        event_menu_li = td.select_one('ul > li:nth-child(2)')
        if event_menu_li:
            menu_name = event_menu_li.get_text(separator='\n', strip=True)
    else:
        # 일반적인 경우 (기존 로직)
        # 일부 HTML은 <td class="menu"><li>...</li> 처럼 ul 없이 li만 옴
        menu_items_li = td.select('ul > li')
        if not menu_items_li:
            menu_items_li = td.find_all('li', recursive=False)
        if menu_items_li:
            # strong.point 태그가 없을 때를 대비해 li 텍스트 전체를 폴백으로 사용
            strong_texts = [s.get_text(strip=True) for s in td.select('li > strong.point')]
            if strong_texts:
                menu_name = '\n'.join(strong_texts)
            else:
                menu_name = '\n'.join(li.get_text(separator=' ', strip=True) for li in menu_items_li)
        else:
            # ul > li 구조가 없는 경우를 위한 폴백
            if pay_tag:
                pay_tag.decompose()
            menu_name = td.get_text(separator='\n', strip=True)

    price = pay_tag.get_text(strip=True) if pay_tag else ''

    # 서울캠퍼스 조식에서 "방학중에는"을 "방학"으로 처리
    if campus_path == "1" and "조식" in meal_time and "방학중에는" in menu_name:
        menu_name = "방학"

    # 메뉴가 없는 날도 빈 칸으로 남겨 월~토 인덱스가 밀리지 않게 한다
    if "등록된 메뉴가" in menu_name or not menu_name.strip():
        return {"name": "", "price": ""}

    return {"name": menu_name, "price": price}


def _fetch_meal_segment(
    campus_path: str,
    today: date,
    seg_start: date,
    seg_end: date,
    caf_id: Optional[str] = None,
) -> Optional[List[Tuple[str, Dict[int, Dict[str, str]]]]]:
    """한 달 구간의 학식 표를 요청해 (식사 이름, {요일인덱스(월=0..토=5): 메뉴}) 목록으로 돌려줍니다."""
    try:
        target_caf_id = caf_id or ("h101" if campus_path == "1" else "h203")
        # payload 구성 (selDate는 공식 페이지가 보내는 값과 동일하게 유지)
        payload = {
            "selCafId": target_caf_id,
            "selWeekFirstDay": seg_start.day,
            "selWeekLastDay": seg_end.day,
            "selYear": seg_start.year,
            "selMonth": f"{seg_start.month:02d}",
            "selDate": today.strftime("%Y%m%d"),
        }

        api_url = f"https://www.hufs.ac.kr/cafeteria/hufs/{campus_path}/getMenu.do"
        response = requests.post(api_url, data=payload, headers=HEADERS, timeout=5)
        response.raise_for_status()

        soup = BeautifulSoup(response.text, 'html.parser')
        table = soup.find('table')
        if not table:
            raise ValueError("학식 표를 찾을 수 없습니다.")
        if _has_merged_cell(table):
            raise ValueError("학식 표에 합쳐진 칸이 있습니다.")

        thead = table.find('thead')
        header_scope = thead if thead is not None else table
        date_spans = header_scope.select('th span.date')
        if not date_spans:
            raise ValueError("학식 머리글 날짜를 찾을 수 없습니다.")

        header_dates: List[date] = []
        for span in date_spans:
            span_id = span.get('id') or ''
            match = MEAL_DATE_ID_RE.match(span_id)
            if not match:
                raise ValueError(f"학식 머리글 날짜 형식이 올바르지 않습니다: {span_id}")
            header_dates.append(date.fromisoformat(match.group(1)))

        expected_dates = [
            seg_start + timedelta(days=offset)
            for offset in range((seg_end - seg_start).days + 1)
        ]
        if len(header_dates) != len(expected_dates) or set(header_dates) != set(expected_dates):
            raise ValueError("학식 머리글 날짜가 요청한 날짜와 다릅니다.")

        tbody = table.find('tbody')
        if tbody is not None:
            body_rows = tbody.find_all('tr')
        else:
            header_rows = {span.find_parent('tr') for span in date_spans}
            body_rows = [row for row in table.find_all('tr') if row not in header_rows]

        parsed_rows: List[Tuple[str, Dict[int, Dict[str, str]]]] = []
        for row in body_rows:
            th = row.find('th')
            tds = row.find_all('td')
            if not th:
                raise ValueError("학식 행에 식사 이름이 없습니다.")
            meal_time = th.get_text(strip=True)
            if not meal_time:
                raise ValueError("학식 행의 식사 이름이 비어 있습니다.")
            if len(tds) != len(header_dates):
                raise ValueError("학식 행의 칸 수가 날짜 수와 다릅니다.")

            day_menus: Dict[int, Dict[str, str]] = {}
            for col_date, td in zip(header_dates, tds):
                if col_date.weekday() == 6:  # 일요일은 넣지 않는다
                    continue
                day_menus[col_date.weekday()] = _extract_meal_cell(td, campus_path, meal_time)

            parsed_rows.append((meal_time, day_menus))

        # 메뉴가 없는 주에도 "등록된 메뉴가 없습니다" 행은 온다. 식사 행이 없으면 점검·오류 페이지로 본다
        if not parsed_rows:
            raise ValueError("학식 표를 찾을 수 없습니다.")
        return parsed_rows
    except Exception as e:
        print(f"Error crawling meals for campus {campus_path}:", str(e))
        return None


def _crawl_meals_by_campus(
    campus_path: str,
    caf_id: Optional[str] = None,
) -> Optional[List[Dict[str, Any]]]:
    """HUFS 학식 API를 호출하여 이번 주 식단 메뉴를 가져옵니다."""
    try:
        kst = timezone(timedelta(hours=9))
        today = datetime.now(kst).date()
        segments = _meal_week_segments(today)

        if len(segments) == 1:
            seg_start, seg_end = segments[0]
            segment_results = [_fetch_meal_segment(campus_path, today, seg_start, seg_end, caf_id)]
        else:
            with ThreadPoolExecutor(max_workers=len(segments)) as pool:
                futures = [
                    pool.submit(_fetch_meal_segment, campus_path, today, seg_start, seg_end, caf_id)
                    for seg_start, seg_end in segments
                ]
                segment_results = [future.result() for future in futures]

        if any(result is None for result in segment_results):
            return None

        merged: Dict[Tuple[str, int], List[Dict[str, str]]] = {}
        for segment_rows in segment_results:
            seen_counts: Dict[str, int] = {}
            for meal_time, day_menus in segment_rows:
                occurrence = seen_counts.get(meal_time, 0)
                seen_counts[meal_time] = occurrence + 1
                key = (meal_time, occurrence)
                if key not in merged:
                    merged[key] = [{"name": "", "price": ""} for _ in range(6)]
                row_menus = merged[key]
                for weekday_idx, menu in day_menus.items():
                    row_menus[weekday_idx] = menu

        return [{"time": meal_time, "menus": menus} for (meal_time, _), menus in merged.items()]
    except Exception as e:
        print(f"Error crawling meals for campus {campus_path}:", str(e))
        return None

def crawl_meals() -> Optional[List[Dict[str, Any]]]:
    """인문캠퍼스 학식 메뉴를 크롤링합니다."""
    return _crawl_meals_by_campus("1")

def crawl_faculty_meals() -> Optional[List[Dict[str, Any]]]:
    """인문캠퍼스 교수회관 석식 메뉴를 크롤링합니다."""
    meals = _crawl_meals_by_campus("1", caf_id="h102")
    if meals is None:
        return None
    return [
        meal for meal in meals
        if "석식" in meal["time"] and any(menu["name"] for menu in meal["menus"])
    ]

def crawl_global_meals() -> Optional[List[Dict[str, Any]]]:
    """글로벌캠퍼스 학식 메뉴를 크롤링합니다."""
    return _crawl_meals_by_campus("2")


# ===============================================================================
# 3. API 엔드포인트
# ===============================================================================

def _build_data_response(
    response: Response,
    crawl_campus_meals,
    crawl_extra_meals=None,
) -> Dict[str, Any]:
    """학사일정·공지 2종·학식(·교수회관 석식)을 동시에 크롤링해 응답 본문을 만들고 캐시 헤더를 정합니다."""
    tasks = [
        (get_schedule, ()),
        (crawl_notices, ("https://www.hufs.ac.kr/hufs/11281/subview.do",)),
        (crawl_notices, ("https://www.hufs.ac.kr/hufs/11282/subview.do",)),
        (crawl_campus_meals, ()),
    ]
    if crawl_extra_meals is not None:
        tasks.append((crawl_extra_meals, ()))

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = [pool.submit(fn, *args) for fn, args in tasks]
        results = [future.result() for future in futures]

    core_results = results[:4]
    schedule, general_notices, haksa_notices, meals = core_results

    # 하나라도 실패(None)했으면 빈 값이 CDN 에 남지 않게 한다. 교수회관 실패는 캐시 정책에 영향을 주지 않는다.
    failed = any(result is None for result in core_results)
    response.headers["Cache-Control"] = NO_STORE if failed else CACHE_DATA

    all_notices = sorted(
        (general_notices or []) + (haksa_notices or []),
        key=lambda x: x.get('date', '0000-00-00'),
        reverse=True
    )
    body: Dict[str, Any] = {
        "schedule": schedule or {},
        "notices": all_notices,
        "meals": meals or [],
    }
    if crawl_extra_meals is not None:
        body["faculty_meals"] = results[4] or []
    body["timestamp"] = datetime.now().isoformat()
    return body

@app.get("/api/data")
def get_all_data(response: Response):
    """인문캠퍼스 데이터를 반환합니다."""
    return _build_data_response(response, crawl_meals, crawl_faculty_meals)

@app.get('/api/global/data')
def get_global_data(response: Response):
    """글로벌캠퍼스 데이터를 반환합니다."""
    return _build_data_response(response, crawl_global_meals)


@app.get("/api/library")
def get_library_seats(response: Response, campus: str = Query("SEOUL")): # 1. response 객체 받기

    # 캐시 시간 1분
    # s-maxage=60: 1분 동안은 저장된 거 보여줌 (학교 서버 보호)
    # stale-while-revalidate=60: 1분 지났으면 1분 더 옛날 거 보여주고 뒤에서 갱신
    # 실패한 응답은 캐시하지 않도록, 성공을 확인한 뒤에만 이 값으로 바꾼다
    response.headers["Cache-Control"] = NO_STORE

    config = LIBRARY_CONFIG.get(campus.upper(), LIBRARY_CONFIG['SEOUL'])
    url = f"https://lib.hufs.ac.kr/pyxis-api/{config['api_path']}/seat-rooms?smufMethodCode=PC&roomTypeId=2&branchGroupId={config['branch_group_id']}"
    
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 ..." 
        }
        response_data = requests.get(url, headers=headers, timeout=10) # 변수명 겹치지 않게 response -> response_data로 변경
        data = response_data.json()
        data['campus'] = campus.upper()

        # 도서관 서버가 오류를 JSON 본문으로 돌려주는 경우도 실패로 본다
        if response_data.ok and data.get('success'):
            response.headers["Cache-Control"] = CACHE_LIBRARY
        return data

    except Exception as e:
        return {"success" : False, "message": str(e)}

@app.get("/api/weather")
def get_weather(response: Response, campus: str = Query("SEOUL")):
    """날씨 정보를 반환합니다."""
    # 아래 오류 경로는 모두 200 으로 응답하므로, 성공을 확인한 뒤에만 캐시를 켠다
    response.headers["Cache-Control"] = NO_STORE
    axis = CAMPUS_AXIS.get(campus.upper(), CAMPUS_AXIS['SEOUL'])
    nx = axis['nx']
    ny = axis['ny']

    # 초단기실황용 base_time
    base_date, base_time = get_base_time()
    
    # 단기예보용 base_time (오늘의 최저/최고 기온을 위해 전날 23:00 발표분 사용)
    kst = timezone(timedelta(hours=9))
    now = datetime.now(kst)
    # 항상 전날 23:00 발표분을 사용하여 오늘의 최고/최저 기온을 얻음
    forecast_date = (now - timedelta(days=1)).strftime('%Y%m%d')
    forecast_time = "2300"
    
    url_current = 'http://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst'
    url_forecast = "http://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"

    # 초단기실황 파라미터
    params_current = {
        'serviceKey': OPENWEATHER_API_KEY,
        'pageNo': '1',
        'numOfRows': '1000',
        'dataType': 'JSON',
        'base_date': base_date,
        'base_time': base_time,
        'nx': nx,
        'ny': ny
    }
    
    # 단기예보 파라미터
    params_forecast = {
        'serviceKey': OPENWEATHER_API_KEY,
        'pageNo': '1',
        'numOfRows': '1000',
        'dataType': 'JSON',
        'base_date': forecast_date,
        'base_time': forecast_time,
        'nx': nx,
        'ny': ny
    }

    try:
        # 초단기실황 API 호출
        response_current = requests.get(url_current, params=params_current, timeout=15)
        response_current.raise_for_status()

        data_current = response_current.json()
        
        # 응답 구조 검증
        if 'response' not in data_current or 'body' not in data_current['response']:
            raise ValueError("Invalid current weather API response structure")
        
        if 'items' not in data_current['response']['body'] or 'item' not in data_current['response']['body']['items']:
            raise ValueError("No items in current weather API response")
        
        items_current = data_current['response']['body']['items']['item']
        
        # items가 리스트가 아닌 경우 처리
        if not isinstance(items_current, list):
            items_current = [items_current]
        
        result = {
            "temp": "-",
            "humidity": "-",
            "rainType": "0",
            "sky": "-",      # 하늘상태
            "tmn": "-",      # 최저기온
            "tmx": "-"       # 최고기온
        }
        
        # 초단기실황 데이터 파싱
        for item in items_current:
            if item['category'] == 'T1H': # 기온
                result['temp'] = item['obsrValue']
            elif item['category'] == 'REH': # 습도
                result['humidity'] = item['obsrValue']
            elif item['category'] == 'PTY': # 강수형태
                result['rainType'] = item['obsrValue']
        
        # 단기예보 API 호출
        response_forecast = requests.get(url_forecast, params=params_forecast, timeout=15)
        response_forecast.raise_for_status()

        data_forecast = response_forecast.json()
        
        if 'response' in data_forecast and 'body' in data_forecast['response']:
            if 'items' in data_forecast['response']['body'] and 'item' in data_forecast['response']['body']['items']:
                items_forecast = data_forecast['response']['body']['items']['item']
                
                # items가 리스트가 아닌 경우 처리
                if not isinstance(items_forecast, list):
                    items_forecast = [items_forecast]
                
                # 단기예보 데이터 파싱
                today_str = now.strftime('%Y%m%d')
                tomorrow_str = (now + timedelta(days=1)).strftime('%Y%m%d')
                
                # SKY는 시간대별로 다르므로 최신 시간대 선택 (오늘 날짜 우선)
                sky_time = '0000'
                sky_date = ''
                # 전날 23:00 발표분에는 오늘과 그 이후 날짜의 TMN, TMX 가 하루에 하나씩 들어 있다
                tmn_found = False
                tmx_found = False
                
                for item in items_forecast:
                    fcst_date = item.get('fcstDate', '')
                    fcst_time = item.get('fcstTime', '0000')
                    category = item.get('category', '')
                    
                    if category == 'SKY': # 하늘상태
                        # 오늘 또는 내일 날짜 확인
                        if fcst_date in [today_str, tomorrow_str]:
                            # 오늘 날짜 우선
                            if fcst_date == today_str:
                                if fcst_time > sky_time:
                                    result['sky'] = item['fcstValue']
                                    sky_time = fcst_time
                                    sky_date = fcst_date
                            elif fcst_date == tomorrow_str:
                                # 오늘 날짜에 SKY가 없을 때만 내일 날짜 사용
                                if sky_date == '' or (sky_date == tomorrow_str and fcst_time > sky_time):
                                    result['sky'] = item['fcstValue']
                                    sky_time = fcst_time
                                    sky_date = fcst_date
                    elif category == 'TMN': # 최저기온
                        if fcst_date == today_str and not tmn_found:
                            result['tmn'] = item['fcstValue']
                            tmn_found = True
                    elif category == 'TMX': # 최고기온
                        if fcst_date == today_str and not tmx_found:
                            result['tmx'] = item['fcstValue']
                            tmx_found = True

        # 현재·최저·최고 기온 중 하나라도 빠진 응답은 캐시하지 않는다
        if all(str(result[key]).strip() not in ("", "-", "None") for key in ("temp", "tmn", "tmx")):
            response.headers["Cache-Control"] = CACHE_WEATHER

        return {
            "status": "success",
            "campus": campus,
            "checkTime": f"{base_date} {base_time[:2]}",
            "forecastTime": f"{forecast_date} {forecast_time[:2]}",
            "data": result
        }

    except requests.exceptions.HTTPError as e:
        print(f"Error fetching weather: {type(e).__name__} (status {e.response.status_code})")
        return {"status": 'error', "message": "날씨 API 서버 에러가 발생했습니다."}
    except ValueError as e:
        # response.json()이 실패하면 ValueError (또는 JSONDecodeError)가 발생합니다.
        print(f"Error fetching weather: {type(e).__name__}")
        return {"status": 'error', "message": "날씨 API로부터 받은 데이터가 올바른 JSON 형식이 아닙니다."}
    except Exception as e:
        print(f"Error fetching weather: {type(e).__name__}")
        return {"status": 'error', "message": "알 수 없는 에러가 발생했습니다."}

# 시간표 요청 엔드포인트
@app.post("/api/timetable")
async def search_timetable(req: SearchRequest):
    full_params = {
        'mName': 'getDataLssnLista',
        'cName': 'hufs.stu1.STU1_C009',
        'org_sect': 'A',
        'ledg_year': req.year,
        'ledg_sessn': req.semester,          # 학기 (1: 1학기, 2: 여름학기, 3: 2학기, 4: 겨울학기)
        'campus': req.campus,                # 캠퍼스 (H1: 서울, H2: 글로벌)
        'crs_strct_cd': req.dept_code,
        'gubun': req.gubun,
        'subjt_nm': req.keyword,
        'won': '', 'cyber': '', 
        'emp_nm': req.professor,
        'pf': req.pf or '%',                 # 누락 시 학교 서버가 0건을 반환하므로 필수
        # 딕셔너리 컴프리헨션으로 d1~d6, t1~t12를 'N'으로 한 번에 생성
        **{f"d{i}": "N" for i in range(1, 7)},
        **{f"t{i}": "N" for i in range(1, 13)}
        }

    # 3. 리액트에서 유저가 선택한 'Y' 값들이 있다면 템플릿에 덮어쓰기
    if req.days:
        full_params.update(req.days)
    if req.times:
        full_params.update(req.times)
    
    # 4. 학교 서버에 요청 전송
    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
        'Referer': 'https://wis.hufs.ac.kr/hufs',
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }

    try:
        response = requests.post("https://wis.hufs.ac.kr/hufs", data=full_params, headers=headers, timeout=10)
        response.raise_for_status()
        
        # 5. 해독 (URI Decoding -> JSON Parsing)
        decoded_text = unquote(response.text)
        data = json.loads(decoded_text)
    
        # 6. 데이터 정제 (리액트가 쓰기 편하게 가공)
        raw_courses = data.get('data', [])
        if not isinstance(raw_courses, list):
            raw_courses = [raw_courses]

        refined_results = []
        for course in raw_courses:
            refined_results.append({
                "c_id": course.get('lssnCd'),          # 학수번호
                "c_name": course.get('subjtNaKr'),     # 과목명
                "professor": course.get('empNm'),      # 담당교수
                "time": course.get('dayTime'),         # 강의시간 + 건물번호
                "area": course.get('comptFldNm'),      # 이수구분
                "credit": course.get('unitNum'),       # 학점
                "capacity": f"{course.get('lectrOffrNo')}/{course.get('lectrConstNo')}", # 인원
                "note": course.get('etc'),             # 비고
                "grade" : course.get('dstGrad')        # 학년
            })
        
        return refined_results

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"학교 서버 통신 오류: {str(e)}")


TIMETABLE_WIS_URL = "https://wis.hufs.ac.kr/hufs"
TIMETABLE_WIS_HEADERS = {
    'Content-Type': 'application/x-www-form-urlencoded',
    'Referer': 'https://wis.hufs.ac.kr/hufs',
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
}
TIMETABLE_DEPT_SPECS = (
    ("major", "process3_1a", {"org_sect": "A"}, "hakkwaName1", "hakkwaCode1"),
    ("liberal", "process4_1a", {}, "fieldName2", "fieldCode2"),
    ("basic", "process4_1b", {}, "fieldName2", "fieldCode2"),
)
TIMETABLE_DEPT_WILDCARD_CODES = frozenset({"3%", "7%"})
TIMETABLE_DEPTS_ERROR_MESSAGE = "학교 서버에서 학과 목록을 가져오지 못했습니다."


def _fetch_timetable_dept_group(
    year: str,
    semester: str,
    campus: str,
    m_name: str,
    extra_params: Dict[str, str],
    name_field: str,
    code_field: str,
) -> Optional[List[Dict[str, str]]]:
    """학교 WIS에서 학과·영역 목록 하나를 조회하고 정제합니다. 실패하면 None을 돌려줍니다."""
    params = {
        "mName": m_name,
        "cName": "hufs.stu1.STU1_C008",
        **extra_params,
        "ledg_year": year,
        "ledg_sessn": semester,
        "campus": campus,
    }
    try:
        res = requests.post(
            TIMETABLE_WIS_URL,
            data=params,
            headers=TIMETABLE_WIS_HEADERS,
            timeout=10,
        )
        res.raise_for_status()
        payload = json.loads(unquote(res.text))
    except Exception as e:
        print(f"Error fetching timetable depts ({m_name}): {type(e).__name__}")
        return None

    if not isinstance(payload, dict) or "dataCount" not in payload:
        return None

    data_count = payload["dataCount"]
    if isinstance(data_count, bool) or not isinstance(data_count, int) or data_count < 0:
        return None

    raw_data = payload.get("data")
    if data_count == 0:
        if raw_data is None or raw_data == []:
            return []
        return None

    if isinstance(raw_data, dict):
        raw_items = [raw_data]
    elif isinstance(raw_data, list):
        raw_items = raw_data
    else:
        return None

    if len(raw_items) != data_count:
        return None

    items: List[Dict[str, str]] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            return None
        name = raw_item.get(name_field)
        code = raw_item.get(code_field)
        if not isinstance(name, str) or not isinstance(code, str) or not name.strip() or not code.strip():
            return None
        items.append({"name": name, "code": code})

    return items


def _has_real_depts(items: List[Dict[str, str]]) -> bool:
    """'전체'(3%, 7%) 외 실제 학과·영역 항목이 하나라도 있는지 확인합니다."""
    return any(item["code"] not in TIMETABLE_DEPT_WILDCARD_CODES for item in items)


@app.get("/api/timetable/depts")
def get_timetable_depts(
    request: Request,
    response: Response,
    year: str = Query(...),
    semester: str = Query(...),
    campus: str = Query(...),
):
    """시간표 검색용 학과·교양·기초 목록을 반환합니다."""
    for key in ("year", "semester", "campus"):
        if len(request.query_params.getlist(key)) > 1:
            raise HTTPException(status_code=400, detail="중복된 파라미터는 허용되지 않습니다.")

    kst = timezone(timedelta(hours=9))
    current_year = datetime.now(kst).year
    allowed_years = {str(y) for y in range(current_year - 2, current_year + 2)}
    if year not in allowed_years:
        raise HTTPException(status_code=400, detail="허용되지 않은 연도입니다.")
    if semester not in ("1", "2", "3", "4"):
        raise HTTPException(status_code=400, detail="허용되지 않은 학기입니다.")
    if campus not in ("H1", "H2"):
        raise HTTPException(status_code=400, detail="허용되지 않은 캠퍼스입니다.")

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {
            key: pool.submit(
                _fetch_timetable_dept_group,
                year,
                semester,
                campus,
                m_name,
                extra_params,
                name_field,
                code_field,
            )
            for key, m_name, extra_params, name_field, code_field in TIMETABLE_DEPT_SPECS
        }
        results = {key: future.result() for key, future in futures.items()}

    if any(items is None for items in results.values()):
        raise HTTPException(
            status_code=502,
            detail=TIMETABLE_DEPTS_ERROR_MESSAGE,
            headers={"Cache-Control": NO_STORE},
        )

    all_ready = all(_has_real_depts(items) for items in results.values())
    response.headers["Cache-Control"] = (
        CACHE_TIMETABLE_DEPTS if all_ready else CACHE_TIMETABLE_DEPTS_EMPTY
    )
    return results

@app.get("/api/app-notices")
def get_app_notices(response: Response):
    """앱 자체 공지사항을 반환합니다. id 내림차순(최신순)으로 정렬."""
    response.headers["Cache-Control"] = CACHE_APP_NOTICES
    notices_path = os.path.join(os.path.dirname(__file__), "app_notices.json")
    with open(notices_path, "r", encoding="utf-8") as f:
        notices = json.load(f)
    return sorted(notices, key=lambda x: x["id"], reverse=True)

# ===============================================================================
# 사용 통계 (GA4 Measurement Protocol 프록시)
# 확장 프로그램이 보낸 이벤트를 검증한 뒤 GA4로 전달한다.
# api_secret은 서버 환경변수에만 두고 클라이언트에 노출하지 않는다.
# ===============================================================================

GA_MEASUREMENT_ID = os.getenv('GA_MEASUREMENT_ID')
GA_API_SECRET = os.getenv('GA_API_SECRET')
GA_ENDPOINT = 'https://www.google-analytics.com/mp/collect'

# 허용된 이벤트 이름 (여기 없는 이벤트는 버린다)
TRACK_EVENT_NAMES = {
    'newtab_open', 'subpage_view', 'campus_select_first', 'campus_change',
    'bg_change', 'bookmark_click', 'bookmark_add', 'bookmark_remove', 'bookmark_pin',
    'bookmark_count_change', 'notice_click', 'library_click', 'random_menu',
    'timetable_search', 'course_add', 'course_remove', 'syllabus_open',
    'feedback_submit', 'dev_intro_open', 'dev_notice_open', 'meal_open', 'setting_open',
    'timetable_search_open',
}
TRACK_PARAM_KEY_RE = re.compile(r'^[a-z][a-z0-9_]{0,39}$')
TRACK_CLIENT_ID_RE = re.compile(r'^[A-Za-z0-9.-]{8,64}$')

class TrackEvent(BaseModel):
    name: str
    params: Dict[str, Union[str, int, float, bool]] = {}

class TrackRequest(BaseModel):
    client_id: str
    session_id: Optional[int] = None
    events: List[TrackEvent]

def _clean_params(params: Dict[str, Any]) -> Dict[str, Any]:
    cleaned = {}
    for key, value in list(params.items())[:10]:
        if not TRACK_PARAM_KEY_RE.match(key):
            continue
        if isinstance(value, str):
            value = value[:100]
        cleaned[key] = value
    return cleaned

@app.post("/api/track", status_code=204)
def track(body: TrackRequest):
    """확장 프로그램 사용 이벤트를 GA4로 전달한다. 실패해도 클라이언트에는 항상 204."""
    if not TRACK_CLIENT_ID_RE.match(body.client_id):
        raise HTTPException(status_code=400, detail="invalid client_id")

    events = []
    for ev in body.events[:25]:
        if ev.name not in TRACK_EVENT_NAMES:
            continue
        params = _clean_params(ev.params)
        # GA4가 활성 사용자·세션으로 집계하려면 두 값이 필요하다
        params.setdefault('engagement_time_msec', 100)
        if body.session_id is not None:
            params['session_id'] = body.session_id
        events.append({'name': ev.name, 'params': params})

    if not events or not GA_MEASUREMENT_ID or not GA_API_SECRET:
        return Response(status_code=204)

    try:
        requests.post(
            GA_ENDPOINT,
            params={'measurement_id': GA_MEASUREMENT_ID, 'api_secret': GA_API_SECRET},
            json={'client_id': body.client_id, 'events': events},
            timeout=3,
        )
    except requests.RequestException:
        pass
    return Response(status_code=204)

# ===============================================================================
# 일일 사용 통계 리포트 (Vercel Cron → Slack)
# vercel.json의 crons가 매일 14:00 UTC(23:00 KST)에 호출한다.
# Vercel은 Authorization: Bearer $CRON_SECRET 헤더를 붙여 보내므로 이것으로만 허용한다.
# ===============================================================================

@app.get("/api/cron/daily-report")
def cron_daily_report(authorization: Optional[str] = Header(default=None)):
    secret = os.getenv("CRON_SECRET")
    if not secret or authorization != f"Bearer {secret}":
        raise HTTPException(status_code=401, detail="unauthorized")

    # google-auth 등 무거운 의존성을 끌고 오므로, 다른 엔드포인트의 콜드 스타트를 위해 여기서만 import 한다
    import daily_report
    try:
        return daily_report.run()
    except daily_report.ReportConfigError as e:
        raise HTTPException(status_code=500, detail=f"설정 누락: {e}")
    except (requests.RequestException, daily_report.GoogleAuthError) as e:
        # 메시지에는 웹훅 주소 같은 비밀값이 들어갈 수 있어 오류 종류만 남긴다
        print(f"[daily-report] 전송 실패: {type(e).__name__}")
        raise HTTPException(status_code=502, detail=f"외부 API 오류: {type(e).__name__}")

@app.get("/")
def root():
    """API 서버의 상태를 확인하기 위한 기본 엔드포인트"""
    return {"message": "HUFS Clock API is running."}
