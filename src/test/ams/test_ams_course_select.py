from __future__ import annotations

from westlake_survival import ams


class Response:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload


class Session:
    def __init__(self):
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url.endswith("/student/for-std/course-select"):
            return Response(text="course-selection/?token=mock-token")
        return self.request("GET", url, **kwargs)

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        path = url.rsplit("/course-select", 1)[1]
        data = {
            "/students": ["student-1"],
            "/open-turns/student-1": [{"id": 7, "allowEnter": True}],
            "/query-lesson/student-1/7": {
                "lessons": [{"id": 9, "lessonCode": "2620_EST3000_0001", "scheduleGroups": [{"id": 3}]}]
            },
            "/add-predicate": "predicate-1",
            "/predicate-response/student-1/predicate-1": {"success": True, "result": {"9": ""}},
            "/add-request": "request-1",
            "/add-drop-response/student-1/request-1": {"success": True, "data": "ok"},
        }
        return Response({"result": 0, "data": data.get(path)})


def test_select_course_single_shot(monkeypatch):
    session = Session()
    monkeypatch.setattr(ams, "login", lambda: session)
    monkeypatch.setattr(ams.time, "sleep", lambda _: None)
    result = ams.select_course("2620_EST3000_0001")
    assert result["success"] is True
    assert [call[0] for call in session.calls].count("POST") == 3


def test_resolve_numeric_lesson_is_local():
    assert ams.resolve_lesson(42)["id"] == 42


def test_resolve_lesson_falls_through_unrelated_selected_pool(monkeypatch):
    class Client:
        def request(self, method, path, **kwargs):
            if path == "/students":
                return ["student-1"]
            if path == "/open-turns/student-1":
                return [{"id": 7, "allowEnter": True}]
            if path == "/query-lesson/student-1/7":
                return {"lessons": []}
            if path == "/simplest-lessons/7":
                return [{"id": 11, "lessonCode": "TARGET_0001"}]
            raise AssertionError(f"unexpected request {method} {path}")

    monkeypatch.setattr(
        ams,
        "selected_lessons",
        lambda *args, **kwargs: [{"id": 99, "lessonCode": "UNRELATED_0001"}],
    )
    result = ams.resolve_lesson("TARGET_0001", 7, "student-1", _client=Client())
    assert result["id"] == 11
