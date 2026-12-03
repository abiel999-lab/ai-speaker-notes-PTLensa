import json
import time
from uuid import uuid4

from fastapi import FastAPI
from starlette.testclient import TestClient

from app.api.admin_routes import browser_router, router
from app.core.auth import COOKIE_NAME, SessionManager
from app.core.config import Settings
from app.core.deck_tools_admin import read_deck_tool_activity


def write_job(root, kind, status="completed", age=0, **extra):
    job_id = str(uuid4())
    task = root / ("a" * 24) / job_id
    task.mkdir(parents=True)
    (task / "state.json").write_text(json.dumps({
        "kind": kind, "id": job_id, "status": status, "updated": time.time() - age, **extra
    }))
    return job_id


def test_activity_reports_retained_metadata_and_filters_jobs(tmp_path):
    job_id = write_job(tmp_path, "fix", mode="inspection", filename="private.pptx", questions=["private"])
    write_job(tmp_path, "fix", status="processing", age=601, error="private diagnostic")
    write_job(tmp_path, "fix", status="processing", progress=45, model="gpt-6.1-terra")
    write_job(tmp_path, "fix", status="processing", age=7201)
    write_job(tmp_path, "fix", age=8 * 86400)
    write_job(tmp_path, "qa")
    broken = tmp_path / ("a" * 24) / str(uuid4())
    broken.mkdir()
    (broken / "state.json").write_text("{")

    results = read_deck_tool_activity(tmp_path, "fix", "inspection")
    assert results["counts"] == {"completed": 0, "failed": 1, "processing": 1, "inspection": 1}
    assert results["total"] == 3
    assert results["accounts"] == 1
    assert [item["id"] for item in results["jobs"]] == [job_id]
    assert "private" not in json.dumps(results)
    assert read_deck_tool_activity(tmp_path, "fix", "failed")["jobs"][0]["interrupted"]
    assert read_deck_tool_activity(tmp_path, "fix", "processing")["jobs"][0]["progress"] == 45


def test_deck_tools_admin_requires_role_and_renders_requested_pages(tmp_path):
    write_job(tmp_path, "update")
    app = FastAPI()
    app.state.settings = Settings(auth_enabled=True, deck_tools_admin_path=tmp_path)
    app.state.session_manager = SessionManager("x" * 48)
    app.include_router(router)
    app.include_router(browser_router)
    endpoint = "/api/v1/admin/deck-tools/update"
    with TestClient(app) as client:
        assert client.get(endpoint).status_code == 401
        for roles, expected in [(("user",), 403), (("admin",), 200)]:
            token, _ = app.state.session_manager.issue("tester", terms_version=app.state.settings.terms_version, roles=roles)
            client.cookies.set(COOKIE_NAME, token)
            assert client.get(endpoint).status_code == expected
        result = client.get(endpoint)
        assert result.headers["cache-control"] == "no-store"
        assert result.json()["total"] == 1
        for page, kind in {"qa-prep": "qa", "ppt-fixer": "fix", "presentation-ai": "update"}.items():
            reply = client.get("/admin/" + page)
            assert reply.status_code == 200
            assert f'data-deck-monitor="{kind}"' in reply.text
        response = client.get("/admin/presentation-ai")
        assert 'id="pa-generations"' in response.text
        assert 'id="update-powerpoint"' in response.text
