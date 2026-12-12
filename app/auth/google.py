"""Sign in with Google: OpenID Connect authorization code flow with PKCE.

The browser is sent to Google with a random ``state`` (tied to a short-lived cookie), a
``nonce`` and a PKCE challenge. On the way back the API, not the browser, exchanges the code
for an ID token over a server-to-server call and verifies it: signature against Google's
published keys, audience, issuer, expiry, nonce, a verified email, and an allowed Workspace
domain (``hd`` claim and the email's domain must both match).
"""

import base64
import hashlib
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from fastapi.concurrency import run_in_threadpool

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ["https://accounts.google.com", "accounts.google.com"]


class GoogleAuthError(Exception):
    """The answer from Google could not be trusted (exchange failed or token invalid)."""


class GoogleDomainError(GoogleAuthError):
    """A valid Google account, but not a verified account on an allowed domain."""


@dataclass(frozen=True)
class GoogleIdentity:
    sub: str
    email: str
    first_name: str
    last_name: str
    # Google profile picture (``picture`` claim), only kept as an https link; None otherwise.
    # Defaults to None so a sign-up pending in Redis from before this field still loads.
    picture: str | None = None


@dataclass(frozen=True)
class Pkce:
    verifier: str
    challenge: str

    @classmethod
    def new(cls) -> "Pkce":
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        return cls(verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii"))


class GoogleOAuth:
    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, allowed_domains: list[str]):
        self.client_id = client_id
        self._client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.allowed_domains = {domain.lower() for domain in allowed_domains}
        self._jwks = jwt.PyJWKClient(JWKS_URL, cache_keys=True)

    def authorization_url(self, state: str, nonce: str, code_challenge: str) -> str:
        query = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            # Hint for the account chooser only; the domain is enforced on the ID token.
            "hd": next(iter(self.allowed_domains)) if len(self.allowed_domains) == 1 else "*",
            "prompt": "select_account",
        }
        return f"{AUTH_URL}?{urlencode(query)}"

    async def exchange_code(self, code: str, code_verifier: str) -> str:
        """Server-to-server: trade the authorization code for an ID token."""
        try:
            async with httpx.AsyncClient(timeout=10) as http:
                response = await http.post(
                    TOKEN_URL,
                    data={
                        "code": code,
                        "client_id": self.client_id,
                        "client_secret": self._client_secret,
                        "redirect_uri": self.redirect_uri,
                        "grant_type": "authorization_code",
                        "code_verifier": code_verifier,
                    },
                )
        except httpx.HTTPError as exc:
            raise GoogleAuthError("token endpoint unreachable") from exc
        id_token = response.json().get("id_token") if response.status_code == 200 else None
        if not isinstance(id_token, str):
            raise GoogleAuthError(f"code exchange refused ({response.status_code})")
        return id_token

    async def verify_id_token(self, id_token: str, nonce: str) -> GoogleIdentity:
        try:
            # Fetching Google's keys is blocking I/O (cached afterwards): keep it off the loop.
            key = await run_in_threadpool(self._jwks.get_signing_key_from_jwt, id_token)
            claims = jwt.decode(
                id_token,
                key.key,
                algorithms=["RS256"],
                audience=self.client_id,
                issuer=ISSUERS,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise GoogleAuthError(f"invalid ID token: {exc}") from exc
        if claims.get("nonce") != nonce:
            raise GoogleAuthError("nonce mismatch")
        return identity_from_claims(claims, self.allowed_domains)


def identity_from_claims(claims: dict, allowed_domains: set[str]) -> GoogleIdentity:
    email = str(claims.get("email", "")).strip().lower()
    domain = email.rpartition("@")[2]
    hosted_domain = str(claims.get("hd", "")).lower()
    if claims.get("email_verified") is not True or domain not in allowed_domains or hosted_domain != domain:
        raise GoogleDomainError(f"account not allowed: {domain or 'no email'}")
    local = email.partition("@")[0]
    return GoogleIdentity(
        sub=str(claims["sub"]),
        email=email,
        first_name=str(claims.get("given_name") or local).strip(),
        last_name=str(claims.get("family_name") or "").strip(),
        picture=_picture(claims.get("picture")),
    )


PICTURE_MAX_LENGTH = 2048  # same limit as any avatarUrl


def _picture(value: object) -> str | None:
    """The ``picture`` claim when it is an https link with a host, else None (it becomes avatarUrl)."""
    if not isinstance(value, str) or len(value) > PICTURE_MAX_LENGTH:
        return None
    parts = urlsplit(value)
    return value if parts.scheme == "https" and parts.hostname else None
