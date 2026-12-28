"""S3-01: create a post, and read it by id (its author and the author's connections only)."""

from datetime import datetime

import pytest
from bson import ObjectId
from prometheus_client import REGISTRY

from app.posts.schemas import POST_MAX_LENGTH
from app.posts.store import AUTHOR_NEWEST_INDEX, POSTS, with_authors
from app.users.store import USERS
from tests.test_connections_answer import STAFF
from tests.test_connections_send import _send, started  # noqa: F401
from tests.test_profiles import STUDENT, TEACHER, _sign_up


@pytest.fixture
def ada(started):  # noqa: F811
    return _sign_up(started, STUDENT)


@pytest.fixture
def alan(started):  # noqa: F811
    return _sign_up(started, TEACHER)


@pytest.fixture
def grace(started):  # noqa: F811
    return _sign_up(started, STAFF)


def _post(client, headers, text="Hello Horizon"):
    return client.post("/posts", json={"text": text}, headers=headers)


def _read(client, headers, post_id):
    return client.get(f"/posts/{post_id}", headers=headers)


def _stored(client, post_id):
    return client.portal.call(client.app.state.db[POSTS].find_one, {"_id": ObjectId(post_id)})


def _link(client, asker, asked, verb=None):
    """``asker`` sends ``asked`` a request; ``asked`` answers it with ``verb`` (accept, reject) if given."""
    (_, asker_headers), (asked_id, asked_headers) = asker, asked
    sent = _send(client, asker_headers, asked_id)
    assert sent.status_code == 201, sent.text
    if verb:
        answered = client.post(f"/connections/{sent.json()['id']}/{verb}", headers=asked_headers)
        assert answered.status_code == 200, answered.text


def _created_total():
    return REGISTRY.get_sample_value("posts_created_total")


# ---------- POST /posts ----------


def test_a_post_is_stored_and_returned(started, ada):  # noqa: F811
    ada_id, headers = ada
    response = _post(started, headers, "  Hello Horizon  ")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["author"] == {"id": ada_id, "firstName": "Ada", "lastName": "Lovelace", "avatarUrl": None}
    assert body["text"] == "Hello Horizon"  # trimmed

    stored = _stored(started, body["id"])
    assert stored["authorId"] == ObjectId(ada_id)  # an ObjectId, as the feed (#49) reads it
    assert stored["text"] == "Hello Horizon"
    assert set(stored) == {"_id", "authorId", "text", "createdAt"}
    assert datetime.fromisoformat(body["createdAt"]) == stored["createdAt"]  # same instant, to the ms


def test_the_201_matches_what_a_later_read_returns(started, ada):  # noqa: F811
    _, headers = ada
    created = _post(started, headers).json()
    assert _read(started, headers, created["id"]).json() == created


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"text": ""},
        {"text": "   \n "},
        {"text": "x" * (POST_MAX_LENGTH + 1)},
        {"text": 42},
        {"text": "hi", "authorId": "6b0b8e4c90f036645dc31e47"},  # the author is the caller, never the body
    ],
)
def test_an_invalid_post_is_refused(started, ada, body):  # noqa: F811
    _, headers = ada
    assert started.post("/posts", json=body, headers=headers).status_code == 422
    assert started.portal.call(started.app.state.db[POSTS].count_documents, {}) == 0


def test_the_longest_post_is_accepted(started, ada):  # noqa: F811
    _, headers = ada
    assert _post(started, headers, "x" * POST_MAX_LENGTH).status_code == 201


def test_a_post_is_counted(started, ada):  # noqa: F811
    _, headers = ada
    before = _created_total()
    _post(started, headers)
    assert _created_total() == before + 1


def test_the_first_post_creates_the_index_if_startup_could_not(started, ada):  # noqa: F811
    _, headers = ada
    started.app.state.post_indexes_ready = False
    assert _post(started, headers).status_code == 201
    indexes = started.portal.call(started.app.state.db[POSTS].index_information)
    assert indexes[AUTHOR_NEWEST_INDEX]["key"] == [("authorId", 1), ("createdAt", -1), ("_id", -1)]


def test_the_index_exists_after_startup(started):  # noqa: F811
    # The posts collection does not exist yet: the index created at startup made it.
    indexes = started.portal.call(started.app.state.db[POSTS].index_information)
    assert indexes[AUTHOR_NEWEST_INDEX]["key"] == [("authorId", 1), ("createdAt", -1), ("_id", -1)]


# ---------- GET /posts/{id} ----------


def test_the_author_reads_their_post(started, ada):  # noqa: F811
    _, headers = ada
    post_id = _post(started, headers).json()["id"]
    assert _read(started, headers, post_id).status_code == 200


@pytest.mark.parametrize("asker_is_author", [True, False])
def test_a_connection_reads_the_post_whoever_asked(started, ada, alan, asker_is_author):  # noqa: F811
    _link(started, *((ada, alan) if asker_is_author else (alan, ada)), verb="accept")
    post_id = _post(started, ada[1]).json()["id"]
    response = _read(started, alan[1], post_id)
    assert response.status_code == 200
    assert response.json()["text"] == "Hello Horizon"


@pytest.mark.parametrize("verb", [None, "reject"], ids=["pending", "rejected"])
def test_a_link_that_is_not_accepted_does_not_open_the_post(started, ada, alan, verb):  # noqa: F811
    _link(started, ada, alan, verb=verb)
    post_id = _post(started, ada[1]).json()["id"]
    assert _read(started, alan[1], post_id).status_code == 404


def test_a_stranger_gets_the_404_of_a_missing_post(started, ada, grace):  # noqa: F811
    post_id = _post(started, ada[1]).json()["id"]
    hidden = _read(started, grace[1], post_id)
    missing = _read(started, grace[1], str(ObjectId()))
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json()  # nothing tells the two apart


def test_a_connection_of_a_connection_does_not_read_the_post(started, ada, alan, grace):  # noqa: F811
    _link(started, ada, alan, verb="accept")
    _link(started, alan, grace, verb="accept")
    post_id = _post(started, ada[1]).json()["id"]
    assert _read(started, grace[1], post_id).status_code == 404


def test_a_post_id_must_be_an_object_id(started, ada):  # noqa: F811
    assert _read(started, ada[1], "not-an-id").status_code == 422


# ---------- no token ----------


@pytest.mark.parametrize(("method", "path"), [("POST", "/posts"), ("GET", "/posts/6b0b8e4c90f036645dc31e47")])
def test_posts_need_a_token(client, method, path):
    assert client.request(method, path, json={"text": "hi"}).status_code == 401


# ---------- the author (#61, horizon-web #50) ----------


def _users(client):
    return client.app.state.db[USERS]


def test_a_post_shows_its_authors_current_name_and_avatar(started, ada, alan):  # noqa: F811
    (ada_id, ada_headers), (_, alan_headers) = ada, alan
    _link(started, ada, alan, verb="accept")
    post_id = _post(started, ada_headers).json()["id"]
    started.patch(
        "/users/me", json={"firstName": "Augusta", "avatarUrl": "https://example.com/ada.png"}, headers=ada_headers
    )

    author = _read(started, alan_headers, post_id).json()["author"]  # read by a connection
    assert author == {
        "id": ada_id,
        "firstName": "Augusta",  # read at each request, never copied into the post
        "lastName": "Lovelace",
        "avatarUrl": "https://example.com/ada.png",
    }


def test_a_post_whose_author_is_gone_is_a_404(started, ada):  # noqa: F811
    ada_id, headers = ada
    post_id = _post(started, headers).json()["id"]
    started.portal.call(_users(started).delete_one, {"_id": ObjectId(ada_id)})
    response = _read(started, headers, post_id)
    assert response.status_code == 404
    assert response.json() == {"detail": "Post not found"}


def test_an_account_that_is_gone_cannot_post(started, ada):  # noqa: F811
    ada_id, headers = ada
    started.portal.call(_users(started).delete_one, {"_id": ObjectId(ada_id)})
    response = _post(started, headers)
    assert response.status_code == 404
    assert response.json() == {"detail": "User not found"}
    assert started.portal.call(started.app.state.db[POSTS].count_documents, {}) == 0  # nothing stored


def test_the_authors_of_many_posts_are_read_in_one_query(started, ada, alan, monkeypatch):  # noqa: F811
    (ada_id, ada_headers), (alan_id, alan_headers) = ada, alan
    ids = [_post(started, ada_headers, "one").json()["id"], _post(started, alan_headers, "two").json()["id"]]
    ids.append(_post(started, ada_headers, "three").json()["id"])
    docs = [_stored(started, post_id) for post_id in ids]
    started.portal.call(_users(started).delete_one, {"_id": ObjectId(alan_id)})

    db = started.app.state.db
    queries = []
    real_find = type(db[USERS]).find

    def counting_find(collection, *args, **kwargs):
        if collection.name == USERS:
            queries.append(args)
        return real_find(collection, *args, **kwargs)

    monkeypatch.setattr(type(db[USERS]), "find", counting_find)
    posts = started.portal.call(with_authors, db, docs, ada_id)

    assert len(queries) == 1
    assert [post.text for post in posts] == ["one", "three"]  # in order, alan's post left out
    assert started.portal.call(with_authors, db, [], ada_id) == []
