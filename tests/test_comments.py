"""S4-02: comment on a post, read the comments page by page, delete one's own (#73)."""

import json

import pytest
from bson import ObjectId

from app.connections.store import CONNECTIONS
from app.export_openapi import OPENAPI_FILE
from app.interactions.comments import COMMENTS, POST_OLDEST_INDEX
from app.interactions.schemas import COMMENT_MAX_LENGTH
from app.users.store import USERS
from tests.test_connections_send import started  # noqa: F401
from tests.test_likes import post_id  # noqa: F401
from tests.test_posts import _link, _post, _read, ada, alan, grace  # noqa: F401


def _comment(client, headers, post, text="Nice"):
    return client.post(f"/posts/{post}/comments", json={"text": text}, headers=headers)


def _comments(client, headers, post, **params):
    return client.get(f"/posts/{post}/comments", params=params, headers=headers)


def _delete(client, headers, post, comment):
    return client.delete(f"/posts/{post}/comments/{comment}", headers=headers)


def _count(client, headers, post):
    return _read(client, headers, post).json()["commentCount"]


def _texts(response):
    return [item["text"] for item in response.json()["items"]]


def test_a_comment_is_stored_returned_and_counted(started, ada, alan, post_id):  # noqa: F811
    response = _comment(started, alan[1], post_id, "  Nice  ")
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["postId"], body["text"]) == (post_id, "Nice")  # trimmed
    assert body["author"] == {"id": alan[0], "firstName": "Alan", "lastName": "Turing", "avatarUrl": None}
    assert _comments(started, ada[1], post_id).json() == {"items": [body], "nextCursor": None}
    assert _count(started, ada[1], post_id) == 1
    (item,) = started.get("/feed", headers=alan[1]).json()["items"]
    assert (item["commentCount"], item["likeCount"]) == (1, 0)

    stored = started.portal.call(started.app.state.db[COMMENTS].find_one, {})
    assert set(stored) == {"_id", "postId", "authorId", "text", "createdAt"}
    assert (stored["postId"], stored["authorId"]) == (ObjectId(post_id), ObjectId(alan[0]))


@pytest.mark.parametrize(
    "body",
    [{}, {"text": ""}, {"text": " \n "}, {"text": "x" * (COMMENT_MAX_LENGTH + 1)}, {"text": 1}, {"text": "a", "b": 1}],
)
def test_an_invalid_comment_is_refused(started, alan, post_id, body):  # noqa: F811
    assert started.post(f"/posts/{post_id}/comments", json=body, headers=alan[1]).status_code == 422
    assert _count(started, alan[1], post_id) == 0


def test_the_longest_comment_is_accepted(started, alan, post_id):  # noqa: F811
    assert _comment(started, alan[1], post_id, "é" * COMMENT_MAX_LENGTH).status_code == 201


def test_comments_are_read_oldest_first_page_by_page(started, ada, alan, post_id):  # noqa: F811
    ids = [_comment(started, (ada, alan)[n % 2][1], post_id, f"c{n}").json()["id"] for n in range(5)]
    other = _post(started, ada[1]).json()["id"]
    _comment(started, ada[1], other, "elsewhere")

    first = _comments(started, ada[1], post_id, limit=2)
    assert (_texts(first), first.json()["nextCursor"]) == (["c0", "c1"], ids[1])
    # Between two pages: the last comment read is deleted and a new one is added.
    assert _delete(started, alan[1], post_id, ids[1]).status_code == 204
    _comment(started, ada[1], post_id, "c5")
    second = _comments(started, ada[1], post_id, limit=2, cursor=ids[1])
    assert _texts(second) == ["c2", "c3"]
    last = _comments(started, ada[1], post_id, limit=2, cursor=second.json()["nextCursor"])
    assert (_texts(last), last.json()["nextCursor"]) == (["c4", "c5"], None)


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 51}, {"cursor": "nope"}])
def test_a_wrong_page_is_refused(started, ada, post_id, params):  # noqa: F811
    assert _comments(started, ada[1], post_id, **params).status_code == 422


def test_only_its_author_deletes_a_comment(started, ada, alan, post_id):  # noqa: F811
    comment = _comment(started, alan[1], post_id).json()["id"]
    refused = _delete(started, ada[1], post_id, comment)  # not even the post's author
    assert (refused.status_code, refused.json()) == (403, {"detail": "Only its author can delete a comment"})
    assert _count(started, ada[1], post_id) == 1

    assert _delete(started, alan[1], post_id, comment).status_code == 204
    assert _delete(started, alan[1], post_id, comment).status_code == 404  # and the count moves once
    assert _count(started, ada[1], post_id) == 0
    assert _texts(_comments(started, ada[1], post_id)) == []


def test_a_comment_is_only_found_under_its_own_post(started, ada, alan, post_id):  # noqa: F811
    comment = _comment(started, alan[1], post_id).json()["id"]
    other = _post(started, ada[1]).json()["id"]
    assert _delete(started, alan[1], other, comment).status_code == 404
    assert _count(started, alan[1], post_id) == 1


def test_a_stranger_sees_the_404_of_a_missing_post(started, alan, grace, post_id):  # noqa: F811
    comment = _comment(started, alan[1], post_id).json()["id"]
    for post in (post_id, str(ObjectId())):
        for response in (_comment(started, grace[1], post), _comments(started, grace[1], post)):
            assert (response.status_code, response.json()) == (404, {"detail": "Post not found"})
    # A 403 here would say that the post and the comment exist.
    assert _delete(started, grace[1], post_id, comment).status_code == 404
    assert _count(started, alan[1], post_id) == 1


def test_an_author_can_delete_after_losing_access_to_the_post(started, ada, alan, post_id):  # noqa: F811
    comment = _comment(started, alan[1], post_id).json()["id"]
    started.portal.call(started.app.state.db[CONNECTIONS].delete_many, {})
    assert _comments(started, alan[1], post_id).status_code == 404
    assert _delete(started, alan[1], post_id, comment).status_code == 204
    assert _count(started, ada[1], post_id) == 0


def test_an_account_that_is_gone(started, ada, alan, post_id):  # noqa: F811
    """Its comments are left out, like its posts, and its token cannot comment any more."""
    _comment(started, alan[1], post_id, "gone")
    _comment(started, ada[1], post_id, "here")
    started.portal.call(started.app.state.db[USERS].delete_one, {"_id": ObjectId(alan[0])})
    assert _texts(_comments(started, ada[1], post_id)) == ["here"]
    refused = _comment(started, alan[1], post_id)
    assert (refused.status_code, refused.json()) == (404, {"detail": "User not found"})


def test_comments_and_posts_share_a_rate_limit(started, ada, alan, post_id):  # noqa: F811
    settings = started.app.state.settings
    settings.rate_limit_posts_per_window = 2
    settings.rate_limit_window_seconds = 86_400  # no window boundary in the middle of the test
    assert _comment(started, alan[1], post_id).status_code == 201
    assert _post(started, alan[1]).status_code == 201
    refused = _comment(started, alan[1], post_id)
    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) > 0
    assert _comments(started, alan[1], post_id).status_code == 200  # reading is not limited
    assert _comment(started, ada[1], post_id).status_code == 201  # someone else's budget


def test_the_first_comment_creates_the_index_if_startup_could_not(started, alan, post_id):  # noqa: F811
    comments = started.app.state.db[COMMENTS]
    started.portal.call(comments.drop)
    started.app.state.comment_indexes_ready = False
    assert _comment(started, alan[1], post_id).status_code == 201
    indexes = started.portal.call(comments.index_information)
    assert indexes[POST_OLDEST_INDEX]["key"] == [("postId", 1), ("_id", 1)]


@pytest.mark.parametrize(("method", "path"), [("POST", ""), ("GET", ""), ("DELETE", "/6b0b8e4c90f036645dc31e47")])
def test_comments_need_a_token(client, method, path):
    url = f"/posts/6b0b8e4c90f036645dc31e47/comments{path}"
    assert client.request(method, url, json={"text": "hi"}).status_code == 401


def test_the_comment_routes_are_in_the_contract():
    paths = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))["paths"]
    comments, one = paths["/posts/{post_id}/comments"], paths["/posts/{post_id}/comments/{comment_id}"]
    assert set(comments["post"]["responses"]) == {"201", "401", "404", "422", "429", "503"}
    assert set(comments["get"]["responses"]) == {"200", "401", "404", "422", "503"}
    assert set(one["delete"]["responses"]) == {"204", "401", "403", "404", "422", "503"}
    for operation in (comments["post"], comments["get"], one["delete"]):
        for code, answer in operation["responses"].items():
            assert code == "204" or "$ref" in answer["content"]["application/json"]["schema"]
