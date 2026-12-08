"""Browser-bound sign-in for the Notes-backed product hosts."""
from __future__ import annotations

import hmac
import re
import secrets
import time
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.core.auth import COOKIE_NAME, request_identity

router = APIRouter(include_in_schema=False)
NOTES = "https://notepreso.com"
PRICING = NOTES + "/pricing"
FIXER = "https://fixer.notepreso.com"
PRESENTATION = "https://presentation.notepreso.com"
TARGETS = {"fixer": FIXER, "updater": PRESENTATION}
WORKSPACES = {"fixer": "/", "updater": "/deck-update"}
FLOW_COOKIE = "__Secure-np_suite_flow"
RELOGIN_COOKIE = "__Secure-np_suite_relogin"
CODE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
HANDOFF = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
# Presentation generates v4 IDs. Reserve v8 for the Deck Update workspace.
UPDATE_DRAFT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-8[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")


def new_update_draft() -> str:
    return str(UUID(int=(uuid4().int & ~(15 << 76)) | (8 << 76)))


def update_draft_path(draft: str) -> str:
    return "/app?draft=" + draft


def host_product(request: Request) -> str | None:
    host = request.headers.get("host", "").lower()
    return next((name for name, origin in TARGETS.items() if origin[8:] == host), None)


def cookie_options(request):
    return {"secure": request.app.state.settings.app_env == "production",
            "httponly": True, "samesite": "lax", "path": "/"}


def legacy_product_redirect(request: Request, product: str) -> RedirectResponse | None:
    # Migrate only once the edge has exposed the canonical host. During a
    # staged deployment, the legacy page remains reachable on Notes.
    live = request.headers.get("x-np-suite-products", "").split(",")
    if product in live:
        return RedirectResponse(TARGETS[product] + WORKSPACES[product], status_code=307)
    return None


@router.get("/auth/suite/start")
def start(request: Request, page: str = "", handoff: str = "", draft: str = "", update_job: str = ""):
    product = host_product(request)
    if not product:
        raise HTTPException(404)
    state = secrets.token_urlsafe(32)
    destination = "/how-to" if page == "guide" else WORKSPACES[product]
    if product == "updater" and page != "guide":
        if page == "projects":
            destination = "/app"
        elif UPDATE_DRAFT.fullmatch(draft):
            destination = update_draft_path(draft)
            if HANDOFF.fullmatch(update_job):
                destination += "&update_job=" + update_job
        if HANDOFF.fullmatch(handoff):
            destination += "#handoff=" + handoff
    request.app.state.suite_sessions.put("flow", state, [product, destination], 600)
    url = NOTES + "/auth/suite/connect?" + urlencode({"product": product, "state": state})
    response = RedirectResponse(url, status_code=303)
    response.set_cookie(FLOW_COOKIE, state, max_age=600, **cookie_options(request))
    return response


@router.get("/auth/suite/connect")
def connect(request: Request, product: str, state: str):
    if request.headers.get("host", "").lower() != "notepreso.com" or product not in TARGETS or not CODE.fullmatch(state):
        raise HTTPException(400, "Invalid sign-in request.")
    suite = request.app.state.suite_sessions
    flow = suite.read("flow", state)
    if not flow or flow[0] != product:
        raise HTTPException(400, "Sign-in expired. Return to the workspace and try again.")
    identity = request_identity(request)
    if identity is None:
        path = "/auth/suite/connect?" + urlencode({"product": product, "state": state})
        return RedirectResponse("/auth/login?return_to=" + quote(path, safe=""), status_code=303)
    if product == "fixer" and flow[1] != "/how-to":
        if request.app.state.entitlements.account_snapshot(identity.owner_key)["plan"] != "pro":
            return RedirectResponse(PRICING, status_code=303, headers={"Cache-Control": "no-store"})
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(401, "Sign in with your NotePreso account.")
    code = suite.issue("handoff", {"product": product, "state": state, "session": token}, 75)
    return RedirectResponse(TARGETS[product] + "/auth/suite/return#code=" + code, status_code=303)


@router.get("/auth/suite/return")
def return_page(request: Request):
    product = host_product(request)
    if not product:
        raise HTTPException(404)
    return request.app.state.suite_templates.TemplateResponse(
        request=request, name="suite_auth.html",
        context={"title": "Synchronizing your NotePreso account", "callback": "/auth/suite/redeem",
                 "return_path": WORKSPACES[product]},
    )


class Redeem(BaseModel):
    code: str = Field(min_length=43, max_length=43)


@router.post("/auth/suite/redeem")
def redeem(request: Request, payload: Redeem):
    product = host_product(request)
    if not product or request.headers.get("origin") != TARGETS[product]:
        raise HTTPException(403, "Origin not allowed.")
    suite = request.app.state.suite_sessions
    state = request.cookies.get(FLOW_COOKIE, "")
    ticket = suite.read("handoff", payload.code)
    if not ticket or ticket["product"] != product or not hmac.compare_digest(ticket["state"], state):
        raise HTTPException(400, "Sign-in expired or belongs to another browser.")
    if not suite.consume("handoff", payload.code):
        raise HTTPException(400, "Sign-in has already been used.")
    flow = suite.consume("flow", state)
    identity = request.app.state.session_manager.parse(ticket["session"])
    if not flow or not identity or suite.is_revoked(identity.owner_key, identity.issued_at):
        raise HTTPException(400, "Sign in again to continue.")
    response = JSONResponse({"next": flow[1]})
    remaining = max(1, identity.expires_at - int(time.time()))
    response.set_cookie(COOKIE_NAME, ticket["session"], max_age=remaining, **cookie_options(request))
    response.delete_cookie(FLOW_COOKIE, **cookie_options(request))
    return response


@router.get("/auth/suite/logout/{code}")
def finish_logout(request: Request, code: str):
    if not CODE.fullmatch(code):
        raise HTTPException(404)
    fields = request.app.state.suite_sessions.consume("logout", code)
    if fields is None:
        return RedirectResponse("/auth/login?return_to=/app&reauth=true", status_code=303)
    oidc = request.app.state.oidc_client
    nonce = secrets.token_urlsafe(24)
    response = request.app.state.suite_templates.TemplateResponse(
        request=request, name="suite_auth.html",
        context={"title": "Signing out of NotePreso", "logout_action": oidc.discovery()["end_session_endpoint"],
                 "fields": fields, "logout_nonce": nonce},
    )
    request.state.logout_csp = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; "
        "form-action 'self' https://login.notepreso.com; base-uri 'none'; frame-ancestors 'none'"
    )
    response.headers["Content-Security-Policy"] = request.state.logout_csp
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(RELOGIN_COOKIE, "1", max_age=300, **cookie_options(request))
    return response
