"""Zitadel management-API access shared by the modules that talk to it.

Local dev (self-hosted Zitadel via docker-compose) auto-provisions a
machine user + long-lived PAT on first init (see
compose/zitadel/firstinstance.yaml), mounted from the `zitadel-pat` volume
— read once, lazily, since it does not exist yet at import time on a cold
stack.

The cluster's Zitadel Cloud org has no such auto-provisioning. Instead this
app authenticates as a **Service User** via RFC 7523 JWT Profile: it
self-signs a short-lived assertion with a Zitadel-issued RSA key
(a mounted JSON file, see app/core/secret_files.py) and
exchanges it for a bearer token, caching that token until shortly before
it expires. It is a machine identity granted org-management rights, for
calling Zitadel's Management/Auth v2 APIs directly.

The remaining caller is the customer SPA's email verification (app/modules/user/auth):
Zitadel owns the mailbox and the verification state, and core-api only asks it to send
and re-check.
"""
import logging
import time

import httpx
import jwt

from app.core import secret_files
from app.core.settings import settings

logger = logging.getLogger(__name__)

ISSUER = settings.zitadel.issuer
PAT_PATH = "/pat/zitadel-automation.pat"
# Reserved scope that authorizes a JWT-Profile token for Zitadel's own
# Management/Auth APIs (not a placeholder — see Zitadel's "JWT Profile"
# docs under Service Users).
_MANAGEMENT_SCOPE = "openid urn:zitadel:iam:org:project:id:zitadel:aud"

REQUEST_TIMEOUT_SECONDS = 10


def client() -> httpx.AsyncClient:
    """The client the email verification calls take."""
    return httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS)

_pat_cache: str | None = None
_token_cache: tuple[str, float] | None = None  # (access_token, expires_at monotonic)


def _read_pat_file() -> str | None:
    try:
        with open(PAT_PATH) as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


def _build_assertion() -> str:
    now = int(time.time())
    creds = secret_files.get("zitadel")
    return jwt.encode(
        {
            "iss": creds["USER_ID"],
            "sub": creds["USER_ID"],
            "aud": ISSUER,
            "iat": now,
            "exp": now + 60,
        },
        creds["PRIVATE_KEY"],
        algorithm="RS256",
        headers={"kid": creds["KEY_ID"]},
    )


def _fetch_jwt_profile_token() -> tuple[str, float]:
    # ponytail: sync httpx call inside otherwise-async request handlers —
    # acceptable since this only runs once per cache lifetime (tens of
    # minutes), not per-request. Swap for an async prefetch loop if that
    # assumption stops holding (e.g. very short-lived Zitadel tokens).
    resp = httpx.post(
        f"{ISSUER}/oauth/v2/token",
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": _build_assertion(),
            "scope": _MANAGEMENT_SCOPE,
        },
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["access_token"], time.monotonic() + data["expires_in"] - 60


def get_pat() -> str:
    global _pat_cache, _token_cache
    if _pat_cache is None:
        _pat_cache = _read_pat_file() or ""
    if _pat_cache:
        return _pat_cache
    if _token_cache is None or time.monotonic() >= _token_cache[1]:
        _token_cache = _fetch_jwt_profile_token()
    return _token_cache[0]


def auth_header() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_pat()}"}


# --- Email verification for the customer SPA (app/modules/user/auth) --------
# The v2 user service acting on another user needs user.read / user.write on that user's org.


async def email_verified(client: httpx.AsyncClient, user_id: str) -> bool:
    """Whether Zitadel has the user's email as verified right now (a token can be older than the verification).
    Raises on any failure."""
    resp = await client.get(f"{ISSUER}/v2/users/{user_id}", headers=auth_header())
    resp.raise_for_status()
    return ((resp.json().get("user") or {}).get("human") or {}).get("email", {}).get("isVerified") is True


async def send_email_verification(client: httpx.AsyncClient, user_id: str, url_template: str) -> None:
    """Have Zitadel mail the user a fresh verification code, through the instance's active SMTP provider and its
    "Verify email" message text. The link is `url_template` with {{.UserID}}, {{.Code}} and {{.OrgID}} filled in; a
    new code replaces any earlier link. Raises on any failure."""
    resp = await client.post(
        f"{ISSUER}/v2/users/{user_id}/email/send",
        headers=auth_header(),
        json={"sendCode": {"urlTemplate": url_template}},
    )
    resp.raise_for_status()
