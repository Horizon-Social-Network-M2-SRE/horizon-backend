"""Sign in and sign up with a Horizon Google account, against a fake Google (no network)."""

import asyncio
import json
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.auth.google import GoogleAuthError, GoogleDomainError, GoogleIdentity, GoogleOAuth, identity_from_claims
from app.auth.security import hash_password
from app.users.store import USERS

ALLOWED = {"horizon-tech.tn", "horizon-university.tn"}
NEW = GoogleIdentity(sub="g-new", email="nour.saidi@horizon-tech.tn", first_name="Nour", last_name="Saidi")
EXISTING = GoogleIdentity(sub="g-old", email="ada@horizon-university.tn", first_name="Ada", last_name="Lovelace")


class FakeGoogle:
    """Stands in for GoogleOAuth: the authorization code says who signs in."""

    def __init__(self):
        self.nonces: list[str] = []

    def authorization_url(self, state, nonce, code_challenge):
        self.nonces.append(nonce)
        return f"https://accounts.google.com/o/oauth2/v2/auth?state={state}&nonce={nonce}"

    async def exchange_code(self, code, code_verifier):
        if code == "bad":
            raise GoogleAuthError("refused")
        return code

    async def verify_id_token(self, id_token, nonce):
        assert nonce == self.nonces[-1]  # the nonce sent to Google is the one checked
        if id_token == "gmail":
            raise GoogleDomainError("account not allowed: gmail.com")
        return {"new": NEW, "existing": EXISTING}[id_token]


@pytest.fixture
def google(services_client):
    fake = FakeGoogle()
    services_client.app.state.google = fake
    return fake


def _start(client):
    response = client.get("/auth/google/start", follow_redirects=False)
    assert response.status_code == 302
    return parse_qs(urlparse(response.headers["location"]).query)["state"][0]


def _callback(client, **params):
    return client.get("/auth/google/callback", params=params, follow_redirects=False)


def _users(client):
    return client.portal.call(client.app.state.db[USERS].find({}).to_list)


# ---------- the whole flow ----------


def test_new_horizon_account_signs_up_with_a_role(services_client, google):
    state = _start(services_client)
    response = _callback(services_client, code="new", state=state)
    assert response.status_code == 303
    assert response.headers["location"] == "/register/google"

    pending = services_client.get("/auth/google/signup")
    assert pending.json() == {"email": NEW.email, "firstName": "Nour", "lastName": "Saidi"}

    created = services_client.post(
        "/auth/google/signup",
        json={"firstName": "Nour", "lastName": "Saidi", "userType": "teacher", "speciality": "Networks"},
    )
    assert created.status_code == 201
    token = created.json()["access_token"]
    assert services_client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert services_client.cookies.get("refresh_token")

    [user] = _users(services_client)
    assert user["email"] == NEW.email and user["googleSub"] == "g-new" and user["speciality"] == "Networks"
    assert "passwordHash" not in user
    assert user["searchKeys"] == ["nour saidi", "saidi"]  # found by search like a password account
    # The pending sign-up is single-use.
    assert services_client.get("/auth/google/signup").status_code == 404


def test_first_google_link_takes_the_account_over(services_client, google):
    # Register does not verify emails: someone may have registered this address with a password.
    db = services_client.app.state.db
    services_client.portal.call(
        db[USERS].insert_one,
        {"email": EXISTING.email, "passwordHash": hash_password("pass-word-1"), "firstName": "Ada"},
    )
    squatter = services_client.post("/auth/login", data={"username": EXISTING.email, "password": "pass-word-1"})
    old_access = squatter.json()["access_token"]
    old_refresh = services_client.cookies.get("refresh_token")

    response = _callback(services_client, code="existing", state=_start(services_client))
    assert response.status_code == 303
    assert response.headers["location"] == "/feed"
    assert services_client.post("/auth/refresh").status_code == 200  # the Google owner is signed in

    [user] = _users(services_client)
    assert user["googleSub"] == "g-old"
    assert "passwordHash" not in user
    # The password set before the link no longer works, and its open session has ended.
    login = services_client.post("/auth/login", data={"username": EXISTING.email, "password": "pass-word-1"})
    assert login.status_code == 401
    assert services_client.get("/auth/me", headers={"Authorization": f"Bearer {old_access}"}).status_code == 401
    replay = services_client.post("/auth/refresh", headers={"Cookie": f"refresh_token={old_refresh}"})
    assert replay.status_code == 401


def test_later_google_sign_ins_keep_the_other_sessions(services_client, google):
    _callback(services_client, code="new", state=_start(services_client))
    created = services_client.post(
        "/auth/google/signup", json={"firstName": "Nour", "lastName": "Saidi", "userType": "student", "major": "SRE"}
    )
    first_access = created.json()["access_token"]
    _callback(services_client, code="new", state=_start(services_client))  # signs in again, no link
    assert services_client.get("/auth/me", headers={"Authorization": f"Bearer {first_access}"}).status_code == 200


@pytest.mark.parametrize("configured", [True, False])
def test_the_web_app_can_ask_whether_google_is_on(services_client, configured):
    services_client.app.state.google = FakeGoogle() if configured else None
    assert services_client.get("/auth/google").json() == {"enabled": configured}


def test_google_account_without_password_cannot_sign_in_with_a_password(services_client, google):
    _callback(services_client, code="new", state=_start(services_client))
    services_client.post(
        "/auth/google/signup", json={"firstName": "Nour", "lastName": "Saidi", "userType": "student", "major": "SRE"}
    )
    login = services_client.post("/auth/login", data={"username": NEW.email, "password": "not-a-real-password"})
    assert login.status_code == 401


# ---------- refusals go back to sign-in with a reason ----------


@pytest.mark.parametrize(
    ("params", "reason"),
    [
        ({"code": "gmail"}, "google_domain"),
        ({"code": "bad"}, "google_failed"),
        ({"error": "access_denied"}, "google_cancelled"),
    ],
)
def test_refusals_go_back_to_sign_in(services_client, google, params, reason):
    response = _callback(services_client, state=_start(services_client), **params)
    assert response.status_code == 303
    assert response.headers["location"] == f"/login?error={reason}"
    assert _users(services_client) == []


def test_forged_or_replayed_state_is_refused(services_client, google):
    state = _start(services_client)
    forged = _callback(services_client, code="new", state="forged")
    assert forged.headers["location"] == "/login?error=google_failed"
    # The real state is still single-use: the second try fails.
    _start(services_client)  # a new flow replaces the cookie, so the old state no longer matches it
    replayed = _callback(services_client, code="new", state=state)
    assert replayed.headers["location"] == "/login?error=google_failed"


def test_state_must_match_this_browser(services_client, google):
    state = _start(services_client)
    services_client.cookies.delete("google_state", path="/auth/google")
    response = _callback(services_client, code="new", state=state)
    assert response.headers["location"] == "/login?error=google_failed"


def test_without_a_google_client_the_button_explains_it(services_client):
    services_client.app.state.google = None
    response = services_client.get("/auth/google/start", follow_redirects=False)
    assert response.headers["location"] == "/login?error=google_unavailable"


def test_signup_needs_a_pending_google_sign_in(services_client, google):
    body = {"firstName": "Nour", "lastName": "Saidi", "userType": "student", "major": "SRE"}
    assert services_client.post("/auth/google/signup", json=body).status_code == 404


def test_signup_never_takes_the_email_from_the_body(services_client, google):
    _callback(services_client, code="new", state=_start(services_client))
    body = {"firstName": "N", "lastName": "S", "userType": "student", "major": "SRE", "email": "x@horizon-tech.tn"}
    assert services_client.post("/auth/google/signup", json=body).status_code == 422


# ---------- ID token checks (real RS256 signature, no network) ----------


@pytest.fixture
def signer(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    oauth = GoogleOAuth("client-1", "secret", "https://example.com/cb", sorted(ALLOWED))
    monkeypatch.setattr(oauth._jwks, "get_signing_key_from_jwt", lambda token: jwt.PyJWK.from_dict(_jwk(key)))

    def sign(**overrides):
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": "client-1",
            "sub": "123",
            "iat": now,
            "exp": now + 300,
            "nonce": "n-1",
            "email": "Nour.Saidi@horizon-tech.tn",
            "email_verified": True,
            "hd": "horizon-tech.tn",
            "given_name": "Nour",
            "family_name": "Saidi",
        }
        claims.update(overrides)
        return jwt.encode(
            {k: v for k, v in claims.items() if v is not None}, key, algorithm="RS256", headers={"kid": "k1"}
        )

    return oauth, sign, key


def _jwk(key):
    return {
        **json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())),
        "kid": "k1",
        "alg": "RS256",
        "use": "sig",
    }


def test_valid_id_token_gives_the_identity(signer):
    oauth, sign, _ = signer
    identity = _run(oauth.verify_id_token(sign(), "n-1"))
    assert identity == GoogleIdentity(
        sub="123", email="nour.saidi@horizon-tech.tn", first_name="Nour", last_name="Saidi"
    )


@pytest.mark.parametrize(
    "overrides",
    [{"aud": "someone-else"}, {"iss": "https://evil.example"}, {"exp": int(time.time()) - 10}, {"nonce": "other"}],
)
def test_untrusted_id_tokens_are_refused(signer, overrides):
    oauth, sign, _ = signer
    with pytest.raises(GoogleAuthError):
        _run(oauth.verify_id_token(sign(**overrides), "n-1"))


def test_token_signed_by_another_key_is_refused(signer):
    oauth, _, _ = signer
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    forged = jwt.encode(
        {
            "iss": "https://accounts.google.com",
            "aud": "client-1",
            "sub": "1",
            "iat": now,
            "exp": now + 60,
            "nonce": "n-1",
        },
        other,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    with pytest.raises(GoogleAuthError):
        _run(oauth.verify_id_token(forged, "n-1"))


@pytest.mark.parametrize(
    "claims",
    [
        {"email": "nour@gmail.com", "email_verified": True},  # not a Horizon domain
        {"email": "nour@horizon-tech.tn", "email_verified": True},  # no hd: not a Workspace account
        {"email": "nour@horizon-tech.tn", "email_verified": True, "hd": "evil.tn"},  # hd and email disagree
        {"email": "nour@horizon-tech.tn", "email_verified": False, "hd": "horizon-tech.tn"},
    ],
)
def test_only_verified_horizon_workspace_accounts_are_allowed(claims):
    with pytest.raises(GoogleDomainError):
        identity_from_claims({"sub": "1", **claims}, ALLOWED)


def test_both_horizon_domains_are_allowed():
    for domain in sorted(ALLOWED):
        identity = identity_from_claims(
            {"sub": "1", "email": f"a@{domain}", "email_verified": True, "hd": domain}, ALLOWED
        )
        assert identity.email == f"a@{domain}"


def _run(coro):
    return asyncio.run(coro)
