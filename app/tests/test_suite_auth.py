from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi.templating import Jinja2Templates
from pathlib import Path
import re

from app.api import auth_routes, suite_routes
from app.core.auth import COOKIE_NAME, SessionManager
from app.core.suite_state import SuiteState


def test_browser_bound_handoff_and_logout_revocation(tmp_path):
    app = FastAPI()
    app.include_router(auth_routes.router)
    app.include_router(suite_routes.router)
    app.state.settings = SimpleNamespace(
        app_env="production", auth_enabled=True, auth_provider="keycloak",
        terms_version="current", keycloak_enabled=True,
        keycloak_client_id="notes", persistent_session_hours=48,
    )
    app.state.session_manager = SessionManager("test-only-note-preso-session-signing")
    app.state.suite_sessions = SuiteState(tmp_path)
    app.state.db = None
    endpoint = "https://login.notepreso.com/realms/notes/protocol/openid-connect/logout"
    app.state.oidc_client = SimpleNamespace(discovery=lambda: {"end_session_endpoint": endpoint})
    app.state.suite_templates = Jinja2Templates(directory=Path(suite_routes.__file__).parents[1] / "templates")
    token, session = app.state.session_manager.issue("alice", terms_version="current", subject="alice-id")
    app.state.suite_sessions.put("oidc_hint", session.csrf, "test-id-token", 60)

    with TestClient(app, follow_redirects=False) as browser:
        notes = suite_routes.NOTES
        for product, target in suite_routes.TARGETS.items():
            handoff = "52c0680c-5636-491e-a2f1-7e2731c920a2"
            draft = suite_routes.new_update_draft()
            assert UUID(draft).version == 8 and suite_routes.UPDATE_DRAFT.fullmatch(draft)
            params = {"page": "guide"} if product == "fixer" else {"handoff": handoff, "draft": draft}
            expected = "/how-to" if product == "fixer" else "/app?draft=" + draft + "#handoff=" + handoff
            start = browser.get(target + "/auth/suite/start", params=params)
            browser.cookies.set(COOKIE_NAME, token, domain="notepreso.com")
            grant = browser.get(start.headers["location"])
            code = parse_qs(urlsplit(grant.headers["location"]).fragment)["code"][0]
            redeem = target + "/auth/suite/redeem"
            with TestClient(app) as other:
                assert other.post(redeem, headers={"Origin": target}, json={"code": code}).status_code == 400
            assert browser.post(redeem, headers={"Origin": notes}, json={"code": code}).status_code == 403
            response = browser.post(redeem, headers={"Origin": target}, json={"code": code})
            assert response.json() == {"next": expected}
            assert "Domain=" not in response.headers["set-cookie"]
            assert browser.post(redeem, headers={"Origin": target}, json={"code": code}).status_code == 400

        assert browser.post(notes + "/api/v1/auth/logout").status_code == 403
        logout = browser.post(notes + "/api/v1/auth/logout", headers={"X-CSRF-Token": session.csrf})
        assert logout.json()["redirect_url"].startswith(notes + "/auth/suite/logout/")
        handoff_url = logout.json()["redirect_url"]
        handoff = browser.get(handoff_url)
        assert handoff.status_code == 200
        assert f'action="{endpoint}"' in handoff.text
        assert 'name="id_token_hint" value="test-id-token"' in handoff.text
        nonce = re.search(r'<script nonce="([^"]+)">', handoff.text).group(1)
        assert f"'nonce-{nonce}'" in handoff.headers["content-security-policy"]
        assert "form-action 'self' https://login.notepreso.com" in handoff.headers["content-security-policy"]
        assert "<button" not in handoff.text
        assert browser.get(handoff_url).headers["location"] == "/auth/login?return_to=/app&reauth=true"
        with TestClient(app) as stale:
            for target in (notes, *suite_routes.TARGETS.values()):
                assert not stale.get(target + "/api/v1/auth/me", headers={"Cookie": COOKIE_NAME + "=" + token}).json()["authenticated"]
        new_token, _ = app.state.session_manager.issue("alice", terms_version="current", subject="alice-id")
        with TestClient(app) as fresh:
            assert fresh.get(notes + "/api/v1/auth/me", headers={"Cookie": COOKIE_NAME + "=" + new_token}).json()["authenticated"]
