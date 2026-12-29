"""The management session cookie."""

from __future__ import annotations

from typing import Any

from fastapi import Request, Response

from gateway.oidc import issue_session_token


def set_session_cookie(response: Response, request: Request, user_id: Any) -> None:
    """Issue the management session, shared by sign-in and password change.

    Every way in ends in exactly the same credential — a signed ``gw-session``
    cookie — so nothing downstream of authentication needs to know which way in
    the person came. A password change that signs out other sessions issues it
    again for the browser that asked.
    """
    settings: Any = request.app.state.settings
    response.set_cookie(
        settings.session_cookie_name,
        issue_session_token(
            user_id,
            secret=settings.session_secret.get_secret_value(),
            ttl_seconds=settings.session_ttl_seconds,
        ),
        max_age=settings.session_ttl_seconds,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
    )
