"""西湖大学教学系统（AMS）：课表、选课轮次与受控选课操作。

系统形态（2026-10-28 实测）
==========================
``ams.westlake.edu.cn`` 就是「西湖大学教学系统」门户：前端 Vue SPA 在 ``/home/``，
后端网关 ``/portal-service/api/v1/…``。登录走 **IAM 统一认证**：

* ``GET /`` → 302 ``/login`` → 302 ``/sso/login`` → ``iam.westlake.edu.cn/ac/#/index``
  带 ``entityId=https://ams.westlake.edu.cn``（即 IAM 的 CAS 上下文，与 SIS 同一套
  统一密码，不需要另设账号）；
* 经典 CAS（``sso.westlake.edu.cn/cas/login``）**不接**这个 service（返回
  ``Application Not Authorized``），所以走 :func:`westlake_survival.iam.login_for`。

已实测可用的只读接口（``identity=STUDENT``）：

* ``/home/index`` —— 学期名、教学周次、是否在学期内；
* ``/schedule/get-calendars?startDateStr=&endDateStr=&reqType=Date`` —— 课程日程
  （标题 / 起止时间 / 地点）；
* ``/common/home/get-all-menus`` —— 服务菜单，含学籍、学术导师、选课、我的课表
  等子系统链接；
* ``/notice-view/get-all-notice`` —— 通知。

会话：IAM 登录一次后把 ``ams.westlake.edu.cn`` 的 cookie 存入受保护本地会话区
（Windows 下 DPAPI 加密，POSIX 下 0600），之后先用缓存验活，避免每次
都去 IAM 走一遍密码（减少验证码风控与锁号风险）。cookie 只存不打印。
"""

from __future__ import annotations

import os
import re
import time
from datetime import date, timedelta
from http.cookiejar import Cookie as _Cookie
from typing import Any
from urllib.parse import urljoin

from westlake_survival._net import DEFAULT_TIMEOUT
from westlake_survival.discovery import direct_session
from westlake_survival.exceptions import AuthError, WestlakeError
from westlake_survival.sso.session_store import load_session_data, save_session_data

__all__ = [
    "BASE",
    "login",
    "session_alive",
    "overview",
    "schedule",
    "today",
    "menus",
    "notices",
    "course_select_turns",
    "selected_lessons",
    "course_select_status",
    "resolve_lesson",
    "select_course",
    "drop_course",
]

BASE = os.environ.get("WESTLAKE_AMS_BASE", "https://ams.westlake.edu.cn")
PORTAL = BASE + "/portal-service/api/v1"
ENTRY = BASE + "/sso/login"
COURSE_SELECT_API = BASE + "/course-selection-api/api/v1/student/course-select"
_COURSE_TOKEN_RE = re.compile(r"course-selection/\?token=([A-Za-z0-9._~+/=-]+)")

#: 缓存有效期（秒）：8 小时，覆盖一个工作日的反复调用。
_TTL = 8 * 3600


def _save_jar(session) -> None:
    jar = [
        {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
         "expires": c.expires}
        for c in session.cookies
        if "ams.westlake.edu.cn" in (c.domain or "")
    ]
    save_session_data("ams", {"cookies": jar})


def _load_jar():
    """从受保护缓存 cookie 建会话；无缓存或过期返回 ``None``。"""
    payload = load_session_data("ams", _TTL)
    if not payload:
        return None
    jar = payload.get("cookies") or []
    if not jar:
        return None
    session = direct_session()
    for item in jar:
        expires = item.get("expires") or None
        if expires is not None and expires <= 0:
            expires = None
        try:
            session.cookies.set_cookie(_Cookie(
                version=0, name=item["name"], value=item["value"],
                port=None, port_specified=False,
                domain=item["domain"], domain_specified=True, domain_initial_dot=False,
                path=item.get("path") or "/", path_specified=True,
                secure=True, expires=expires,
                discard=expires is None, comment=None, comment_url=None,
                rest={}, rfc2109=False,
            ))
        except Exception:  # noqa: BLE001 - 单条 cookie 异常不影响其余
            continue
    return session


def session_alive(session) -> bool:
    """缓存会话是否还有效（访问一次 home/index，看是否被踢回登录）。"""
    try:
        response = session.get(f"{PORTAL}/home/index", params={"identity": "STUDENT"},
                               timeout=DEFAULT_TIMEOUT, allow_redirects=False)
    except Exception:  # noqa: BLE001 - 网络异常按失效处理
        return False
    return response.status_code == 200 and "json" in response.headers.get("Content-Type", "")


def login(*, force: bool = False):
    """返回已登录的教学系统会话（优先复用缓存 cookie）。"""
    if not force:
        cached = _load_jar()
        if cached is not None and session_alive(cached):
            return cached

    from westlake_survival.iam import login_for
    from westlake_survival.sso import read_credentials

    try:
        sid, password = read_credentials()
    except Exception as exc:
        raise AuthError("未配置统一凭据；先 westlake setup 或网页「设置」页配置") from exc

    session = direct_session()
    login_for(ENTRY, sid, password, session=session)
    if not session_alive(session):
        raise AuthError("统一认证已通过，但教学系统会话未建立（入口或协议可能变化）")
    _save_jar(session)
    return session


def _get_json(session, path: str, params: dict | None = None) -> dict:
    response = session.get(f"{PORTAL}{path}", params=params, timeout=DEFAULT_TIMEOUT)
    if response.status_code in (401, 403) or "iam.westlake.edu.cn" in response.url:
        raise AuthError("教学系统会话失效，请重新登录（westlake ams login）")
    if response.status_code != 200:
        raise WestlakeError(f"教学系统接口 {path} 返回 HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise WestlakeError(f"教学系统接口 {path} 返回非 JSON") from exc
    if payload.get("code") not in (0, None):
        raise WestlakeError(f"教学系统接口 {path} 返回 {payload.get('code')}: {payload.get('msg')}")
    return payload.get("data") or {}


def overview() -> dict:
    """学期名、教学周次、是否在学期内（不含个人身份信息）。"""
    data = _get_json(login(), "/home/index", {"identity": "STUDENT"})
    return {
        "semester": data.get("currentSemester"),
        "week": data.get("weekIndex"),
        "in_semester": data.get("isInSemester"),
        "last_week": data.get("lastWeekIndex"),
    }


def _clean_address(raw: str) -> str:
    """规范化 AMS 拼接粘连的地址串，如去掉重复校区后缀并在楼宇与房号间补空格。"""
    s = (raw or "").strip()
    if not s:
        return ""
    s = re.sub(
        r"[,，]\s*(?:Yungu\s*Campus|Yunqi\s*Campus|云谷校区|云栖校区)\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()
    s = re.sub(r"^Campus\s+of\s+YUNGU\s*", "云谷校区 ", s, flags=re.IGNORECASE)
    s = re.sub(r"^Campus\s+of\s+YUNQI\s*", "云栖校区 ", s, flags=re.IGNORECASE)
    s = re.sub(r"^Yungu\s+Campus\s*", "云谷校区 ", s, flags=re.IGNORECASE)
    s = re.sub(r"^Yunqi\s+Campus\s*", "云栖校区 ", s, flags=re.IGNORECASE)
    s = re.sub(r"([A-Za-z]{3,})([A-Z]\d+[-A-Za-z0-9]*)$", r"\1 \2", s)
    s = re.sub(r"\bAcademic\s+Laboratories\s+", "学术实验室 ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bAcademic\s+Ring\s+", "学术环 ", s, flags=re.IGNORECASE)
    s = re.sub(r"\s{2,}", " ", s).strip()
    s = re.sub(r"^(云谷校区|云栖校区)\s*\1\s*", r"\1 ", s).strip()
    return s


def _merge_addresses(addrs: list[str]) -> str:
    """合并平行教室地址列表，共享同一校区前缀时省略后续重复前缀。"""
    unique: list[str] = []
    for addr in addrs:
        cleaned = _clean_address(addr)
        if cleaned and cleaned not in unique:
            unique.append(cleaned)
    if not unique:
        return ""
    if len(unique) == 1:
        return unique[0]
    for prefix in ("云谷校区", "云栖校区"):
        if unique[0].startswith(prefix):
            rest = [unique[0]]
            for item in unique[1:]:
                if item.startswith(prefix):
                    rest.append(item[len(prefix) :].lstrip())
                else:
                    rest.append(item)
            return " / ".join(x for x in rest if x)
    return " / ".join(unique)


def schedule(start: date | str, end: date | str) -> list[dict]:
    """课程日程：给定日期区间返回排课条目（按开始时间排序，合并平行教室）。"""
    start_s = start.isoformat() if isinstance(start, date) else str(start)
    end_s = end.isoformat() if isinstance(end, date) else str(end)
    data = _get_json(
        login(),
        "/schedule/get-calendars",
        {"startDateStr": start_s, "endDateStr": end_s, "reqType": "Date"},
    )
    days = (data or {}).get("schedule") or {}
    grouped: dict[tuple, dict] = {}
    for day, payload in days.items():
        for item in (payload or {}).get("calendarList") or []:
            whole_day = item.get("isWholeDay") in ("1", 1, True)
            key = (
                day,
                item.get("startTime") or "",
                item.get("endTime") or "",
                item.get("title") or "",
                whole_day,
            )
            addr = item.get("address") or ""
            entry = grouped.get(key)
            if entry is None:
                grouped[key] = {
                    "date": day,
                    "title": key[3],
                    "start": key[1],
                    "end": key[2],
                    "addrs": [addr] if addr else [],
                    "whole_day": whole_day,
                }
            elif addr:
                entry["addrs"].append(addr)

    rows = [
        {
            "date": entry["date"],
            "title": entry["title"],
            "start": entry["start"],
            "end": entry["end"],
            "address": _merge_addresses(entry["addrs"]),
            "whole_day": entry["whole_day"],
        }
        for entry in grouped.values()
    ]
    rows.sort(key=lambda r: (r["date"], r["start"]))
    return rows


def today() -> list[dict]:
    """今天的课程安排。"""
    now = date.today()
    return schedule(now, now)


def this_week() -> list[dict]:
    """本周（周一至周日）的课程安排。"""
    now = date.today()
    monday = now - timedelta(days=now.weekday())
    return schedule(monday, monday + timedelta(days=6))


def menus() -> list[dict]:
    """服务菜单（学籍 / 学术导师 / 选课 / 我的课表 …），带跳转链接。"""
    data = _get_json(login(), "/common/home/get-all-menus", {"identity": "STUDENT"})
    items = data if isinstance(data, list) else []
    return [
        {
            "name": item.get("nameZh") or "",
            "code": item.get("menuCode") or "",
            "href": item.get("href"),
            "parent": item.get("parentId"),
            "show": bool(item.get("show")),
        }
        for item in items
    ]


def notices() -> list[dict]:
    """通知列表（未读 + 全部）。"""
    data = _get_json(login(), "/notice-view/get-all-notice")
    out: list[dict] = []
    for key in ("noReadNotices", "allNotices"):
        for item in (data.get(key) or []):
            out.append(
                {
                    "title": item.get("title") or item.get("noticeTitle") or "",
                    "date": item.get("publishTime") or item.get("createTime") or "",
                    "unread": key == "noReadNotices",
                    "url": item.get("url") or item.get("href") or "",
                }
            )
    return out


# --------------------------------------------------------------------------- #
# Course-selection API.  This client deliberately has no retry/snipe loop.  A
# request can refresh the short-lived handoff token once after HTTP 401, then
# the caller receives the server result unchanged (or a WestlakeError).
# --------------------------------------------------------------------------- #
def _course_token(session) -> str:
    response = session.get(f"{BASE}/student/for-std/course-select", timeout=DEFAULT_TIMEOUT)
    if response.status_code != 200:
        raise WestlakeError(f"选课入口返回 HTTP {response.status_code}")
    match = _COURSE_TOKEN_RE.search(getattr(response, "text", "") or "")
    if not match:
        raise WestlakeError("选课入口未返回有效会话令牌")
    return match.group(1)


class _CourseSelectClient:
    def __init__(self) -> None:
        self.session = login()
        self.token = _course_token(self.session)
        self._refreshed = False

    def request(self, method: str, path: str, *, json_body: dict | None = None) -> Any:
        url = urljoin(COURSE_SELECT_API.rstrip("/") + "/", path.lstrip("/"))
        headers = {"Authorization": self.token, "x-user-locale": "zh"}
        response = self._send(method, url, headers, json_body)
        if response.status_code == 401 and not self._refreshed:
            self._refreshed = True
            self.session = login()
            self.token = _course_token(self.session)
            headers = {"Authorization": self.token, "x-user-locale": "zh"}
            response = self._send(method, url, headers, json_body)
        if response.status_code != 200:
            raise WestlakeError(f"选课接口请求返回 HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise WestlakeError("选课接口请求返回非 JSON") from exc
        if payload.get("result") != 0:
            message = payload.get("message") or "未知业务错误"
            raise WestlakeError(f"选课接口业务失败：{message}")
        return payload.get("data")

    def _send(self, method: str, url: str, headers: dict[str, str], body: dict | None):
        request = getattr(self.session, "request", None)
        if request is not None:
            return request(method, url, headers=headers, json=body, timeout=DEFAULT_TIMEOUT)
        func = getattr(self.session, method.lower())
        kwargs = {"headers": headers, "timeout": DEFAULT_TIMEOUT}
        if body is not None:
            kwargs["json"] = body
        return func(url, **kwargs)


def _first_student(client: _CourseSelectClient, student_id: int | str | None) -> int | str:
    if student_id is not None:
        return student_id
    students = client.request("GET", "/students") or []
    if not students:
        raise WestlakeError("AMS 未找到可用学生身份")
    return students[0]


def _turn_key(turn: dict) -> Any:
    return turn.get("id", turn.get("turnId", turn.get("assoc")))


def _pick_turn(client: _CourseSelectClient, turn_id: int | str | None, student_id: int | str) -> Any:
    if turn_id is not None:
        return turn_id
    turns = course_select_turns(student_id=student_id, _client=client)
    eligible = [t for t in turns if bool(t.get("allowEnter"))]
    if not eligible:
        raise WestlakeError("AMS 未找到允许进入的选课轮次")
    value = _turn_key(eligible[0])
    if value is None:
        raise WestlakeError("AMS 选课轮次缺少 turnId")
    return value


def course_select_turns(
    student_id: int | str | None = None,
    biz_type_id: int | str | None = None,
    *,
    _client: _CourseSelectClient | None = None,
) -> list[dict]:
    """列出本人可见的选课轮次。"""
    client = _client or _CourseSelectClient()
    sid = _first_student(client, student_id)
    path = f"/open-turns/{sid}" if biz_type_id is None else f"/open-turns/{biz_type_id}/{sid}"
    data = client.request("GET", path) or []
    return data if isinstance(data, list) else []


def selected_lessons(
    turn_id: int | str | None = None,
    student_id: int | str | None = None,
    *,
    _client: _CourseSelectClient | None = None,
) -> list[dict]:
    """返回指定轮次已选课程，缺省轮次自动选择可进入轮次。"""
    client = _client or _CourseSelectClient()
    sid = _first_student(client, student_id)
    tid = _pick_turn(client, turn_id, sid)
    data = client.request("GET", f"/selected-lessons/{tid}/{sid}") or []
    return data if isinstance(data, list) else []


def course_select_status(
    turn_id: int | str | None = None,
    student_id: int | str | None = None,
    *,
    _client: _CourseSelectClient | None = None,
) -> dict:
    """返回选课轮次的学分上限与已选学分。"""
    client = _client or _CourseSelectClient()
    sid = _first_student(client, student_id)
    tid = _pick_turn(client, turn_id, sid)
    data = client.request("GET", f"/status/{tid}/{sid}") or {}
    return data if isinstance(data, dict) else {}


def _lesson_matches(item: dict, ref: str) -> bool:
    value = ref.strip().lower()
    return any(str(item.get(key, "")).strip().lower() == value for key in (
        "code", "lessonCode", "teachingClassCode", "courseCode", "name", "courseName"
    ))


def resolve_lesson(
    lesson_ref: int | str,
    turn_id: int | str | None = None,
    student_id: int | str | None = None,
    *,
    _client: _CourseSelectClient | None = None,
) -> dict:
    """将课程节次 ID、数字字符串或教学班代码解析为课程元数据。"""
    if isinstance(lesson_ref, int) or (isinstance(lesson_ref, str) and lesson_ref.strip().isdigit()):
        return {"id": int(lesson_ref), "schedule_group_id": None}
    client = _client or _CourseSelectClient()
    ref = str(lesson_ref).strip()
    if not ref:
        raise WestlakeError("课程节次不能为空")
    sid = _first_student(client, student_id)
    tid = _pick_turn(client, turn_id, sid)
    query = client.request(
        "POST", f"/query-lesson/{sid}/{tid}",
        json_body={"turnId": tid, "studentId": sid, "lessonNameOrCode": ref, "pageNo": 1, "pageSize": 50},
    ) or {}
    lessons = query.get("lessons", []) if isinstance(query, dict) else []
    # Each endpoint can return a non-empty pool that does not contain ref.
    # Match every pool before considering its contents as a fallback.
    pools = [
        [item for item in lessons if isinstance(item, dict)],
        [item for item in selected_lessons(tid, sid, _client=client) if isinstance(item, dict)],
        [item for item in (client.request("GET", f"/simplest-lessons/{tid}") or []) if isinstance(item, dict)],
    ]
    match = next((item for pool in pools for item in pool if _lesson_matches(item, ref)), None)
    if match is None:
        non_empty = next((pool for pool in pools if pool), [])
        if len(non_empty) == 1:
            match = non_empty[0]
    if match is None:
        raise WestlakeError(f"未找到课程节次 {ref}")
    result = dict(match)
    lesson_id = result.get("id", result.get("lessonId"))
    if lesson_id is None:
        raise WestlakeError(f"课程节次 {ref} 缺少 lessonId")
    result["id"] = lesson_id
    groups = result.get("scheduleGroups") or []
    if len(groups) == 1 and isinstance(groups[0], dict):
        result["schedule_group_id"] = groups[0].get("id")
    else:
        result.setdefault("schedule_group_id", None)
    return result


def _poll(client: _CourseSelectClient, path: str, *, attempts: int, interval: float) -> dict:
    for attempt in range(attempts):
        data = client.request("GET", path)
        if data:
            return data if isinstance(data, dict) else {"data": data}
        if attempt + 1 < attempts:
            time.sleep(interval)
    raise WestlakeError("AMS 选课请求轮询超时")


def _predicate_error(data: dict, lesson_id: Any, *, drop: bool = False) -> str | None:
    result = data.get("result") or {}
    item = result.get(str(lesson_id)) if isinstance(result, dict) else None
    if not item:
        return None
    if isinstance(item, dict):
        text = item.get("text") or ""
        if drop and item.get("textZh") == "CONFIRM_MIDTERM_RETAKE":
            return "CONFIRM_MIDTERM_RETAKE"
        if text == "ATTEND" and not drop:
            return "ATTEND"
        raise WestlakeError(item.get("textZh") or item.get("textEn") or text or "选课预检未通过")
    raise WestlakeError(str(item))


def select_course(
    lesson_ref: int | str,
    *,
    turn_id: int | str | None = None,
    virtual_cost: int = 0,
    schedule_group_id: int | str | None = None,
    course_pack_id: int | str | None = None,
    need_attend: bool | None = None,
    student_id: int | str | None = None,
    check_only: bool = False,
) -> dict:
    """单次执行选课预检，并按需提交一次选课请求。"""
    client = _CourseSelectClient()
    sid = _first_student(client, student_id)
    tid = _pick_turn(client, turn_id, sid)
    lesson = resolve_lesson(lesson_ref, tid, sid, _client=client)
    lesson_id = lesson["id"]
    group_id = schedule_group_id if schedule_group_id is not None else lesson.get("schedule_group_id")
    body = {
        "studentAssoc": sid, "courseSelectTurnAssoc": tid,
        "requestMiddleDtos": [{"lessonAssoc": lesson_id, "virtualCost": virtual_cost,
                                "scheduleGroupAssoc": group_id, "courseSubstitutePoolAssoc": None,
                                "substitutedCourseAssoc": None}],
        "coursePackAssoc": course_pack_id,
    }
    predicate_id = client.request("POST", "/add-predicate", json_body=body)
    predicate = _poll(client, f"/predicate-response/{sid}/{predicate_id}", attempts=15, interval=0.5)
    if check_only:
        return predicate
    marker = _predicate_error(predicate, lesson_id)
    if marker == "ATTEND" and need_attend is None:
        raise WestlakeError("选课存在时间冲突，请明确传入 need_attend")
    if need_attend is not None:
        body["requestMiddleDtos"][0]["needAttend"] = need_attend
    request_id = client.request("POST", "/add-request", json_body=body)
    result = _poll(client, f"/add-drop-response/{sid}/{request_id}", attempts=15, interval=1.0)
    if result.get("success") is False:
        error = result.get("errorMessage") or {}
        raise WestlakeError(error.get("textZh") or error.get("textEn") or error.get("text") or "选课请求未成功")
    return result


def drop_course(
    lesson_ref: int | str,
    *,
    turn_id: int | str | None = None,
    course_pack_id: int | str | None = None,
    confirm_midterm_retake: bool = False,
    student_id: int | str | None = None,
    check_only: bool = False,
) -> dict:
    """单次执行退课预检，并按需提交一次退课请求。"""
    client = _CourseSelectClient()
    sid = _first_student(client, student_id)
    tid = _pick_turn(client, turn_id, sid)
    lesson = resolve_lesson(lesson_ref, tid, sid, _client=client)
    lesson_id = lesson["id"]
    predicate_id = client.request("POST", "/drop-predicate", json_body={
        "studentAssoc": sid, "courseSelectTurnAssoc": tid, "lessonAssocSet": [lesson_id],
    })
    predicate = _poll(client, f"/predicate-response/{sid}/{predicate_id}", attempts=15, interval=0.5)
    if check_only:
        return predicate
    marker = _predicate_error(predicate, lesson_id, drop=True)
    if marker == "CONFIRM_MIDTERM_RETAKE" and not confirm_midterm_retake:
        raise WestlakeError("退课涉及期中重修，请明确传入 confirm_midterm_retake")
    body = {
        "studentAssoc": sid, "courseSelectTurnAssoc": tid, "lessonAssocs": [lesson_id],
        "coursePackAssoc": course_pack_id, "confirmMidtermRetake": bool(confirm_midterm_retake),
    }
    request_id = client.request("POST", "/drop-request", json_body=body)
    result = _poll(client, f"/add-drop-response/{sid}/{request_id}", attempts=15, interval=1.0)
    if result.get("success") is False:
        error = result.get("errorMessage") or {}
        raise WestlakeError(error.get("textZh") or error.get("textEn") or error.get("text") or "退课请求未成功")
    return result
