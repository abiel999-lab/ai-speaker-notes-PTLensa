from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

import httpx
import jwt
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from app.core.oidc import OIDC_LOGIN_TTL_SECONDS
from pydantic import BaseModel, Field

from app.core.auth import COOKIE_NAME, request_identity, verify_csrf
from app.api.suite_routes import FLOW_COOKIE, NOTES, cookie_options, host_product
from app.domain.models import JobStatus
from app.core.job_store import JobNotFoundError

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
browser_router = APIRouter(tags=["auth"])
OIDC_COOKIE_NAME = "asn_oidc_state"
AUTH_RECOVERY_HTML = '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer"><title>Continue sign-in | NotePreso</title><link rel="stylesheet" href="/static/auth-recovery.css?v=1"></head><body><main><a href="/" aria-label="NotePreso home"><img src="/static/notepreso-brand-v2.png" alt="NotePreso"></a><h1>Let\'s restart your sign-in</h1><p>Your sign-in session expired or could not be confirmed. Start a fresh sign-in in this browser to continue.</p><p>If you selected a presentation, keep its original tab open. Your selected file may still be available there.</p><a class="primary" href="/auth/login?return_to=%2Fauth%2Fpopup-complete">Start sign-in again →</a><a class="secondary" href="/">Return to NotePreso home</a></main></body></html>'


def _login_recovery(*, unavailable: bool = False):
    # Never reflect provider descriptions, tokens or authorization codes.
    response = HTMLResponse(
        AUTH_RECOVERY_HTML, status_code=503 if unavailable else 400,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
    response.delete_cookie(OIDC_COOKIE_NAME, path="/auth")
    return response


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=512)
    accept_terms: bool = False


class AuthStatus(BaseModel):
    authenticated: bool
    subject: str | None = None
    username: str | None = None
    display_name: str | None = None
    email: str | None = None
    csrf_token: str | None = None
    terms_version: str
    auth_enabled: bool
    auth_provider: str


class LogoutResponse(BaseModel):
    redirect_url: str


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode((value + "=" * (-len(value) % 4)).encode("ascii"))


def _oidc_cookie(request: Request, payload: dict[str, object]) -> str:
    secret = request.app.state.settings.session_secret
    if secret is None:
        raise RuntimeError("Session secret is not configured.")
    encoded = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = _b64url(hmac.new(secret.get_secret_value().encode(), encoded.encode(), hashlib.sha256).digest())
    return f"{encoded}.{signature}"


def _parse_oidc_cookie(request: Request) -> dict[str, object]:
    token = request.cookies.get(OIDC_COOKIE_NAME, "")
    if "." not in token:
        raise HTTPException(status_code=400, detail="OIDC login state is missing.")
    encoded, signature = token.split(".", 1)
    secret = request.app.state.settings.session_secret
    if secret is None:
        raise HTTPException(status_code=503, detail="Session secret is unavailable.")
    expected = _b64url(hmac.new(secret.get_secret_value().encode(), encoded.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        raise HTTPException(status_code=400, detail="OIDC login state is invalid.")
    try:
        payload = json.loads(_b64url_decode(encoded))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="OIDC login state is invalid.") from exc
    if int(payload.get("exp", 0)) < int(time.time()):
        raise HTTPException(status_code=400, detail="OIDC login state has expired.")
    return payload


@router.get("/me", response_model=AuthStatus)
def me(request: Request) -> AuthStatus:
    settings = request.app.state.settings
    identity = request_identity(request)
    return AuthStatus(
        authenticated=identity is not None,
        subject=identity.subject if identity else None,
        username=identity.username if identity else None,
        display_name=identity.display_name if identity else None,
        email=identity.email if identity else None,
        csrf_token=identity.csrf if identity and settings.auth_enabled else None,
        terms_version=settings.terms_version,
        auth_enabled=settings.auth_enabled,
        auth_provider=settings.auth_provider,
    )


@router.post("/login", response_model=AuthStatus)
def login(request: Request, payload: LoginRequest, response: Response) -> AuthStatus:
    settings = request.app.state.settings
    if settings.keycloak_enabled:
        raise HTTPException(status_code=409, detail="Use Keycloak sign-in for this deployment.")
    if not settings.auth_enabled:
        raise HTTPException(status_code=409, detail="Login is disabled for this local deployment.")
    if not settings.auth_configured:
        raise HTTPException(status_code=503, detail="Login is enabled but server credentials are incomplete.")
    if settings.require_terms_acceptance and not payload.accept_terms:
        raise HTTPException(status_code=422, detail="You must accept the Terms of Use and Privacy Notice.")

    client_ip = request.client.host if request.client else "unknown"
    limiter = request.app.state.login_limiter
    limiter.check(client_ip)

    expected_password = settings.auth_password.get_secret_value() if settings.auth_password else ""
    valid_user = secrets.compare_digest(payload.username, settings.auth_username)
    valid_password = secrets.compare_digest(payload.password, expected_password)
    if not (valid_user and valid_password):
        limiter.failure(client_ip)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password.")

    limiter.success(client_ip)
    token, identity = request.app.state.session_manager.issue(
        settings.auth_username,
        terms_version=settings.terms_version,
        subject=settings.auth_username,
        display_name=settings.auth_username,
    )
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=settings.persistent_session_hours * 3600,
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        path="/",
    )
    return AuthStatus(
        authenticated=True,
        username=identity.username,
        display_name=identity.display_name,
        email=identity.email,
        csrf_token=identity.csrf,
        terms_version=settings.terms_version,
        auth_enabled=True,
        auth_provider=settings.auth_provider,
    )


def _start_keycloak_flow(request: Request, *, return_to: str, prompt: str | None = None,
                         verify_subject: str | None = None):
    settings = request.app.state.settings
    if not settings.keycloak_enabled:
        return RedirectResponse("/login", status_code=303)
    if not return_to.startswith("/") or return_to.startswith("//"):
        return_to = "/app"
    oidc = request.app.state.oidc_client
    if verify_subject:
        login_url, state = oidc.new_login(return_to, action="VERIFY_EMAIL")
    else:
        login_url, state = oidc.new_login(return_to, prompt=prompt)
    cookie = _oidc_cookie(
        request,
        {"state": state.state, "verifier": state.verifier, "return_to": state.return_to, "exp": state.expires_at,
         "verify_subject": verify_subject},
    )
    response = RedirectResponse(login_url, status_code=303)
    response.set_cookie(
        OIDC_COOKIE_NAME,
        cookie,
        max_age=OIDC_LOGIN_TTL_SECONDS,
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        path="/auth",
    )
    return response


@browser_router.get("/auth/login")
def keycloak_login(request: Request, return_to: str = "/app", reauth: bool = False):
    return _start_keycloak_flow(request, return_to=return_to, prompt="login" if reauth else None)


@browser_router.get("/auth/register")
def keycloak_register(request: Request, return_to: str = "/app"):
    # Keycloak 26 supports the standards-based Initiating User Registration
    # flow through prompt=create on the normal OIDC authorization endpoint.
    return _start_keycloak_flow(request, return_to=return_to, prompt="create")


@browser_router.get("/auth/verify-preview-email")
def verify_preview_email(request: Request, job_id: UUID, origin: str = "workspace"):
    if not request.app.state.settings.keycloak_enabled:
        raise HTTPException(status_code=404, detail="Email verification is unavailable.")
    identity = request_identity(request)
    if identity is None:
        raise HTTPException(status_code=401, detail="Sign in before verifying your email.")
    destination = "/" if origin == "home" else "/app"
    if identity.email_verified:
        return RedirectResponse(destination, status_code=303)
    try:
        job = request.app.state.store.get(str(job_id))
    except JobNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Preview not found.") from exc
    if job.owner != identity.owner_key:
        raise HTTPException(status_code=404, detail="Preview not found.")
    if not identity.email or job.status != JobStatus.completed or job.options.target_slide_limit is None:
        raise HTTPException(status_code=409, detail="Complete a free preview before verifying your email.")
    return _start_keycloak_flow(request, return_to=destination, verify_subject=identity.owner_key)


@browser_router.get("/auth/callback")
def keycloak_callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None):
    settings = request.app.state.settings
    if not settings.keycloak_enabled:
        raise HTTPException(status_code=404, detail="Keycloak login is not enabled.")
    if error is not None or not code or not state:
        return _login_recovery(unavailable=error == "temporarily_unavailable")
    try:
        stored = _parse_oidc_cookie(request)
        if not hmac.compare_digest(str(stored.get("state", "")), state):
            raise HTTPException(status_code=400, detail="OIDC state mismatch.")
    except HTTPException as exc:
        if exc.status_code != 400:
            raise
        # Never exchange an authorization code without valid browser-bound state.
        return _login_recovery()
    try:
        tokens = request.app.state.oidc_client.exchange(code=code, verifier=str(stored["verifier"]))
        id_token = str(tokens.get("id_token", ""))
        if not id_token:
            return _login_recovery(unavailable=True)
        claims = request.app.state.oidc_client.validate_id_token(id_token)
    except (httpx.HTTPError, jwt.PyJWTError, RuntimeError, ValueError):
        return _login_recovery(unavailable=True)
    subject = str(claims["sub"])
    verify_subject = stored.get("verify_subject")
    if verify_subject:
        current = request_identity(request)
        if current is None or subject != verify_subject or current.owner_key != verify_subject:
            raise HTTPException(status_code=409, detail="Use the same NotePreso account to verify your email.")
    username = str(claims.get("preferred_username") or claims.get("email") or subject)
    email = str(claims.get("email")) if claims.get("email") else None
    display_name = str(claims.get("name") or username)

    if request.app.state.db is not None:
        request.app.state.db.upsert_user(
            subject=subject,
            username=username,
            email=email,
            display_name=display_name,
            welcome_credits=0,  # Free access uses weekly previews, not signup credits.
            welcome_rollout_at=settings.free_welcome_rollout_at,
        )
        request.app.state.db.ensure_subscription(subject)
        request.app.state.db.audit("login", owner=subject, resource_type="session")

    token, session = request.app.state.session_manager.issue(
        username,
        terms_version=settings.terms_version,
        subject=subject,
        email=email,
        display_name=display_name,
        email_verified=claims.get("email_verified") is True,
    )
    suite = getattr(request.app.state, "suite_sessions", None)
    if suite:
        suite.put("oidc_hint", session.csrf, id_token, settings.persistent_session_hours * 3600)
    response = RedirectResponse(str(stored.get("return_to") or "/"), status_code=303)
    response.delete_cookie(OIDC_COOKIE_NAME, path="/auth")
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=settings.persistent_session_hours * 3600,
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        path="/",
    )
    return response


@router.post("/logout", response_model=LogoutResponse)
def logout(request: Request, response: Response) -> LogoutResponse:
    settings = request.app.state.settings
    identity = request_identity(request)
    if identity is not None:
        verify_csrf(request, identity)
    if request.app.state.db is not None and identity is not None:
        request.app.state.db.audit("logout", owner=identity.owner_key, resource_type="session")
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        secure=settings.app_env == "production",
        httponly=True,
        samesite="lax",
    )
    response.delete_cookie(FLOW_COOKIE, **cookie_options(request))
    redirect_url = "/login"
    if settings.keycloak_enabled:
        suite = getattr(request.app.state, "suite_sessions", None)
        if request.headers.get("host", "").split(":")[0] in {"notepreso.com", "www.notepreso.com", "fixer.notepreso.com", "presentation.notepreso.com"} and suite:
            fields = {"client_id": settings.keycloak_client_id, "post_logout_redirect_uri": NOTES + "/"}
            if identity:
                suite.revoke(identity.owner_key, settings.persistent_session_hours * 3600)
                hint = suite.consume("oidc_hint", identity.csrf)
                if hint:
                    fields["id_token_hint"] = hint
            redirect_url = NOTES + "/auth/suite/logout/" + suite.issue("logout", fields, 90)
        else:
            redirect_url = request.app.state.oidc_client.logout_url()
    return LogoutResponse(redirect_url=redirect_url)
