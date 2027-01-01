"""The API over HTTP, checked against the written contract in docs/openapi.yaml."""

from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from app.api import auth
from app.core.config import REPO_ROOT
from app.database.repositories import rows
from app.database.session import new_session
from app.llm.fake import FakeLLM, demo_script, finish
from app.main import app
from app.services.user_service import create_user
from app.workers.tasks import run_job

PASSWORD = "long enough password"
CONTRACT = yaml.safe_load((REPO_ROOT / "docs/openapi.yaml").read_text(encoding="utf-8"))


def fits(body, schema_name):
    schema = {
        "$ref": f"#/components/schemas/{schema_name}",
        "components": CONTRACT["components"],
    }
    Draft202012Validator(schema).validate(body)
    return body


@pytest.fixture
def api(app_env):
    auth._limiters.clear()
    with TestClient(app, base_url="http://test/api/v1/") as client:
        yield client


@pytest.fixture
def login(api):
    def go(email):
        create_user(email, PASSWORD)
        token = api.post("auth/token", json={"email": email, "password": PASSWORD}).json()
        return {"Authorization": f"Bearer {token['access_token']}"}

    return go


def post_task(api, headers, request="Compare things", key=None, **extra):
    key = {"Idempotency-Key": key or uuid4().hex}
    return api.post("tasks", json={"request": request, **extra}, headers={**headers, **key})


def run_waiting_jobs(client=None):
    with new_session() as s:
        jobs = rows(s, "SELECT id FROM jobs WHERE status = 'pending'")
    for job in jobs:
        run_job(job["id"], client)


def test_submit_follow_and_download(api, login):
    me = login("me@example.com")
    fits(api.get("me", headers=me).json(), "User")
    created = post_task(api, me)
    assert created.status_code == 202
    task = fits(created.json(), "TaskAccepted")
    assert created.headers["Location"].endswith(task["id"])
    url = f"tasks/{task['id']}"
    assert fits(api.get(url, headers=me).json(), "TaskDetail")["plan"] is None
    early = api.get(f"{url}/result", headers=me)
    assert early.status_code == 409 and fits(early.json(), "Problem")["code"] == "RESULT_NOT_READY"

    script = demo_script()
    script["act", "summary", 1, 0] = {
        "action": "use_tool",
        "tool": "file_write",
        "arguments": {"name": "a.html", "content": "<b>hello</b>"},
    }
    script["act", "summary", 1, 1] = finish("Saved.")
    run_waiting_jobs(FakeLLM(script))

    detail = fits(api.get(url, headers=me).json(), "TaskDetail")
    assert detail["status"] == "COMPLETED"
    assert {s["step_key"]: s["attempts"] for s in detail["plan"]["steps"]}["options"] == 2
    result = fits(api.get(f"{url}/result", headers=me).json(), "TaskResult")
    file = api.get(f"artifacts/{result['artifacts'][0]['id']}", headers=me)
    assert file.text == "<b>hello</b>"
    assert file.headers["content-disposition"].startswith("attachment")
    done = api.post(f"{url}/cancel", headers=me)
    assert done.status_code == 409 and done.json()["code"] == "TASK_FINISHED"

    other = login("other@example.com")
    for path in (url, f"{url}/result", f"artifacts/{result['artifacts'][0]['id']}"):
        assert api.get(path, headers=other).status_code == 404
    assert api.post(f"{url}/cancel", headers=other).status_code == 404
    assert api.get("tasks", headers=other).json()["items"] == []


def test_login_is_required_and_limited(api, login):
    me = login("me@example.com")
    for headers in (
        {},
        {"Authorization": "Bearer nope"},
        {"Authorization": me["Authorization"][:-3]},
    ):
        response = api.get("tasks", headers=headers)
        assert response.status_code == 401
        fits(response.json(), "Problem")
    codes = [
        api.post("auth/token", json={"email": e, "password": "wrong"}).status_code
        for e in ("me@example.com", "nobody@example.com", "me@example.com", "x@y", "me@example.com")
    ]
    assert codes == [401, 401, 401, 401, 429]  # the login above was the first of five


def test_same_key_creates_one_task(api, login):
    me = login("me@example.com")
    first, again = (post_task(api, me, key="same-key-1") for _ in range(2))
    assert first.json() == again.json()
    assert len(api.get("tasks", headers=me).json()["items"]) == 1
    different = post_task(api, me, "Something else", key="same-key-1")
    assert different.status_code == 409 and different.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_bad_requests_are_refused(api, login):
    me = login("me@example.com")
    assert post_task(api, me, "   ").status_code == 422
    assert post_task(api, me, unknown=1).status_code == 422
    assert post_task(api, me, review_mode="final").status_code == 422  # not built yet
    assert api.post("tasks", json={"request": "x"}, headers=me).status_code == 422  # no key
    assert api.get("tasks?cursor=bad", headers=me).status_code == 422
    leak = api.post("auth/token", json={"email": "a", "password": "hunter2hunter2", "x": 1})
    assert leak.status_code == 422 and "hunter2" not in leak.text


def test_active_task_limit_and_pages(api, login):
    me = login("me@example.com")
    ids = [post_task(api, me, f"task {n}").json()["id"] for n in range(5)]
    sixth = post_task(api, me)
    assert sixth.status_code == 429 and sixth.headers["Retry-After"]
    assert api.post(f"tasks/{ids[0]}/cancel", headers=me).json()["status"] == "CANCELLED"
    assert post_task(api, me).status_code == 202

    seen, cursor = [], ""
    while cursor is not None:
        page = api.get(f"tasks?limit=2{cursor and '&cursor=' + cursor}", headers=me).json()
        seen += [t["id"] for t in page["items"]]
        cursor = page["next_cursor"]
    assert len(seen) == len(set(seen)) == 6 and seen[1:] == ids[::-1]


def test_every_endpoint_is_in_the_contract():
    ours = {
        (path.removeprefix("/api/v1"), method)
        for path, methods in app.openapi()["paths"].items()
        if path.startswith("/api/v1")
        for method in methods
    }
    written = {(path, method) for path, methods in CONTRACT["paths"].items() for method in methods}
    assert len(ours) == 8 and ours <= written


def test_health(api):
    assert api.get("http://test/health/ready").json() == {"postgres": "ok", "redis": "ok"}
