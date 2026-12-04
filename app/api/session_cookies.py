"""
Refresh-token cookie handling (F4).

The refresh token never reaches JavaScript: it is set as an httpOnly, Secure
cookie scoped to the auth endpoints. The admin panel keeps only the short-lived
access token, in memory.

If the panel and the API are on different sites (vercel.app vs railway.app),
browsers that block third-party cookies (Safari) will not send it back; serve
both from one parent domain and set COOKIE_DOMAIN to keep sessions across
reloads there.
"""

from typing import Any, Dict

from fastapi.responses import JSONResponse

from config import settings

COOKIE_PATH = "/api/v1/users"


def session_response(session: Dict[str, Any], extra: Dict[str, Any] = None) -> JSONResponse:
    body = {k: v for k, v in session.items() if k != "refresh_token"}
    if extra:
        body.update(extra)
    response = JSONResponse(body)
    response.set_cookie(
        settings.REFRESH_COOKIE_NAME,
        session["refresh_token"],
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        domain=settings.COOKIE_DOMAIN,
        path=COOKIE_PATH,
    )
    return response


def clear_session_cookie(response: JSONResponse) -> JSONResponse:
    response.delete_cookie(
        settings.REFRESH_COOKIE_NAME,
        path=COOKIE_PATH,
        domain=settings.COOKIE_DOMAIN,
        secure=settings.COOKIE_SECURE,
        httponly=True,
        samesite=settings.COOKIE_SAMESITE,
    )
    return response
