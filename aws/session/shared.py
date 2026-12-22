"""Resolve the signed-in user from the Supabase access token sent by the browser.

The email in a query string or JSON body is only a claim. Handlers must use the
address returned here, otherwise anyone could read, change or cancel another
person's subscription by typing their email.
"""

import json
import os
import urllib.error
import urllib.request


class AuthError(Exception):
    """A request that cannot be tied to a signed-in user."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.payload = {"error": message, "code": code}


def bearer_token(event):
    headers = {str(key).lower(): value for key, value in (event.get("headers") or {}).items()}
    scheme, _, token = str(headers.get("authorization") or "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or any(char.isspace() for char in token):
        raise AuthError(401, "unauthorized", "sign in is required")
    return token


def verified_email(event):
    token = bearer_token(event)
    base_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    api_key = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "")
    if not base_url or not api_key:
        # Fail closed: a missing setting must never turn into open access.
        print("SUPABASE_URL or SUPABASE_PUBLISHABLE_KEY is not configured")
        raise AuthError(500, "auth_not_configured", "authentication is not configured")

    request = urllib.request.Request(
        f"{base_url}/auth/v1/user",
        headers={"apikey": api_key, "Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            user = json.loads(response.read())
    except urllib.error.HTTPError as error:
        if error.code in (400, 401, 403, 404):
            raise AuthError(401, "unauthorized", "sign in is required") from error
        print(f"Supabase session check failed: HTTP {error.code}")
        raise AuthError(503, "auth_unavailable", "authentication is temporarily unavailable") from error
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        print(f"Supabase session check failed: {type(error).__name__}")
        raise AuthError(503, "auth_unavailable", "authentication is temporarily unavailable") from error

    email = str(user.get("email") or "").strip().lower() if isinstance(user, dict) else ""
    if not email:
        raise AuthError(401, "unauthorized", "sign in is required")
    return email
