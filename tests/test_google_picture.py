"""The Google profile picture becomes the avatar of a Google account (#43)."""

import json
from dataclasses import replace

import pytest

from app.auth.google import PICTURE_MAX_LENGTH, identity_from_claims
from app.auth.google_routes import PICTURE_OFFERED, SIGNUP_COOKIE, SIGNUP_PREFIX
from app.auth.security import hash_password
from app.users.store import USERS
from tests.test_google import ALLOWED, EXISTING, NEW, FakeGoogle, _callback, _start

PICTURE = "https://lh3.googleusercontent.com/a/ACg8ocK-picture=s96-c"
OWN = "https://example.com/me.png"
STUDENT = {"firstName": "Nour", "lastName": "Saidi", "userType": "student", "major": "SRE"}


class PictureGoogle(FakeGoogle):
    """FakeGoogle whose identities carry ``picture`` (None: Google sent none)."""

    def __init__(self, picture):
        super().__init__()
        self.picture = picture

    async def verify_id_token(self, id_token, nonce):
        return replace(await super().verify_id_token(id_token, nonce), picture=self.picture)


@pytest.fixture
def google(services_client):
    fake = PictureGoogle(PICTURE)
    services_client.app.state.google = fake
    return fake


def _sign_in(client, code):
    """A Google sign-in; returns the access token (existing account) or None (sent to sign up)."""
    client.cookies.clear()
    response = _callback(client, code=code, state=_start(client))
    assert response.status_code == 303
    if response.headers["location"] != "/feed":
        return None
    refreshed = client.post("/auth/refresh")
    assert refreshed.status_code == 200
    return refreshed.json()["access_token"]


def _sign_up(client):
    assert _sign_in(client, "new") is None
    created = client.post("/auth/google/signup", json=STUDENT)
    assert created.status_code == 201
    return created.json()["access_token"]


def _me(client, token):
    response = client.get("/users/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    return response.json()


def _user(client, email):
    return client.portal.call(client.app.state.db[USERS].find_one, {"email": email})


@pytest.fixture
def existing(services_client):
    """An account made before #43 (or with a password): Google signs it in, it has no avatar yet."""
    db = services_client.app.state.db
    services_client.portal.call(
        db[USERS].insert_one,
        {
            "email": EXISTING.email,
            "googleSub": EXISTING.sub,
            "firstName": "Ada",
            "lastName": "Lovelace",
            "userType": "teacher",
            "speciality": "Maths",
        },
    )


# ---------- sign-up ----------


def test_google_sign_up_takes_the_google_picture(services_client, google):
    token = _sign_up(services_client)
    assert _me(services_client, token)["avatarUrl"] == PICTURE
    assert _user(services_client, NEW.email)[PICTURE_OFFERED] is True


def test_no_picture_from_google_no_avatar(services_client, google):
    google.picture = None
    token = _sign_up(services_client)
    assert _me(services_client, token)["avatarUrl"] is None
    assert PICTURE_OFFERED not in _user(services_client, NEW.email)


def test_a_sign_up_pending_from_before_the_picture_still_works(services_client, google):
    # A pending sign-up stored by the previous version has no "picture" key.
    redis = services_client.app.state.redis
    old = {"sub": NEW.sub, "email": NEW.email, "first_name": "Nour", "last_name": "Saidi"}
    services_client.portal.call(redis.set, SIGNUP_PREFIX + "old-token", json.dumps(old))
    services_client.cookies.set(SIGNUP_COOKIE, "old-token")
    created = services_client.post("/auth/google/signup", json=STUDENT)
    assert created.status_code == 201
    assert "avatarUrl" not in _user(services_client, NEW.email)


# ---------- existing accounts, at their next Google sign-in ----------


@pytest.mark.usefixtures("existing")
def test_an_existing_account_gets_the_picture_at_its_next_sign_in(services_client, google):
    google.picture = None
    token = _sign_in(services_client, "existing")
    assert _me(services_client, token)["avatarUrl"] is None  # now cached without an avatar
    assert PICTURE_OFFERED not in _user(services_client, EXISTING.email)  # nothing offered yet

    google.picture = PICTURE
    token = _sign_in(services_client, "existing")
    assert _me(services_client, token)["avatarUrl"] == PICTURE  # not the stale cached profile


@pytest.mark.usefixtures("existing")
def test_an_avatar_already_set_is_kept(services_client, google):
    db = services_client.app.state.db
    services_client.portal.call(db[USERS].update_one, {"email": EXISTING.email}, {"$set": {"avatarUrl": OWN}})
    token = _sign_in(services_client, "existing")
    assert _me(services_client, token)["avatarUrl"] == OWN


@pytest.mark.usefixtures("existing")
def test_a_removed_picture_does_not_come_back(services_client, google):
    token = _sign_in(services_client, "existing")
    assert _me(services_client, token)["avatarUrl"] == PICTURE
    removed = services_client.patch("/users/me", json={"avatarUrl": None}, headers={"Authorization": f"Bearer {token}"})
    assert removed.status_code == 200

    token = _sign_in(services_client, "existing")
    assert _me(services_client, token)["avatarUrl"] is None


def test_a_linked_password_account_gets_the_picture(services_client, google):
    db = services_client.app.state.db
    services_client.portal.call(
        db[USERS].insert_one,
        {
            "email": EXISTING.email,
            "passwordHash": hash_password("pass-word-1"),
            "firstName": "Ada",
            "lastName": "Lovelace",
            "userType": "teacher",
            "speciality": "Maths",
        },
    )
    token = _sign_in(services_client, "existing")
    assert _me(services_client, token)["avatarUrl"] == PICTURE


# ---------- the claim ----------

_CLAIMS = {"sub": "1", "email": "a@horizon-tech.tn", "email_verified": True, "hd": "horizon-tech.tn"}


def test_an_https_picture_claim_is_kept():
    assert identity_from_claims({**_CLAIMS, "picture": PICTURE}, ALLOWED).picture == PICTURE


@pytest.mark.parametrize(
    "picture",
    [
        None,
        "",
        "http://lh3.googleusercontent.com/a/x",  # not https
        "javascript:alert(1)",
        "https:///no-host",
        "$avatarUrl",  # never a field path
        42,
        "https://lh3.googleusercontent.com/" + "a" * PICTURE_MAX_LENGTH,  # too long
    ],
)
def test_any_other_picture_claim_is_dropped(picture):
    claims = {**_CLAIMS, "picture": picture} if picture is not None else _CLAIMS
    assert identity_from_claims(claims, ALLOWED).picture is None
