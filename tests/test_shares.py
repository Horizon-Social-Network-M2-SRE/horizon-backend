"""S4-03: share a post as a simple repost, which reaches the connections' feeds (#76)."""

import asyncio
import json

import pytest
from bson import ObjectId
from prometheus_client import REGISTRY

from app.export_openapi import OPENAPI_FILE
from app.feed.keys import built_key, feed_key
from app.posts.store import ONE_REPOST_INDEX, POSTS, create_repost
from app.users.store import USERS
from tests.test_connections_send import started  # noqa: F401
from tests.test_fanout import _drain
from tests.test_likes import _like, post_id  # noqa: F401
from tests.test_posts import _link, _post, _read, _stored, ada, alan, grace  # noqa: F401


def _share(client, headers, post):
    return client.post(f"/posts/{post}/share", headers=headers)


def _feed(client, headers):
    _drain(client)
    return client.get("/feed", headers=headers).json()["items"]


def _reposts(client):
    return client.portal.call(client.app.state.db[POSTS].count_documents, {"sharedFromPostId": {"$exists": True}})


def test_a_repost_shows_the_original(started, ada, alan, post_id):  # noqa: F811
    original = _read(started, alan[1], post_id).json()
    assert original["sharedFrom"] is None
    response = _share(started, alan[1], post_id)
    assert response.status_code == 201, response.text
    repost = response.json()
    assert repost["id"] != post_id
    assert (repost["author"]["id"], repost["text"]) == (alan[0], "")
    assert repost["sharedFrom"] == {key: original[key] for key in ("id", "author", "text", "createdAt")}
    assert _read(started, ada[1], repost["id"]).json() == repost
    assert set(_stored(started, repost["id"])) == {"_id", "authorId", "text", "createdAt", "sharedFromPostId"}


@pytest.mark.parametrize("rebuilt", [False, True], ids=["fan-out", "rebuild"])
def test_a_repost_reaches_the_connections_feeds(started, ada, alan, grace, post_id, rebuilt):  # noqa: F811
    """grace knows alan, not ada: she sees ada's post in alan's repost, and only there."""
    _link(started, alan, grace, verb="accept")
    assert _feed(started, grace[1]) == []
    repost = _share(started, alan[1], post_id).json()
    if rebuilt:
        _drain(started)
        started.portal.call(started.app.state.redis.delete, feed_key(grace[0]), built_key(grace[0]))
    assert _feed(started, grace[1]) == [repost]
    assert [item["id"] for item in _feed(started, ada[1])] == [repost["id"], post_id]
    assert _read(started, grace[1], post_id).status_code == 404


def test_sharing_again_answers_the_same_repost(started, ada, alan, post_id):  # noqa: F811
    def shared():
        return REGISTRY.get_sample_value("posts_shared_total")

    before = shared()
    first = _share(started, alan[1], post_id)
    again = _share(started, alan[1], post_id)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert shared() == before + 1
    assert _share(started, ada[1], post_id).status_code == 201  # one per person, the author included


def test_shares_sent_together_make_one_repost(started, alan, post_id):  # noqa: F811
    post = _stored(started, post_id)

    async def together():
        return await asyncio.gather(*(create_repost(started.app, alan[0], post) for _ in range(10)))

    results = started.portal.call(together)
    assert sorted(created for _, created in results) == [False] * 9 + [True]
    assert len({doc["_id"] for doc, _ in results}) == _reposts(started) == 1


def test_sharing_a_repost_shares_the_original(started, ada, alan, grace, post_id):  # noqa: F811
    _link(started, alan, grace, verb="accept")
    _link(started, ada, grace, verb="accept")
    repost = _share(started, alan[1], post_id).json()
    second = _share(started, grace[1], repost["id"])
    assert second.status_code == 201
    assert second.json()["sharedFrom"] == repost["sharedFrom"]
    again = _share(started, alan[1], repost["id"])  # his own repost: he already shared that original
    assert (again.status_code, again.json()["id"]) == (200, repost["id"])


def test_a_post_travels_one_hop_only(started, ada, alan, grace, post_id):  # noqa: F811
    """grace sees ada's post in alan's repost, but does not know ada: she cannot pass it on."""
    _link(started, alan, grace, verb="accept")
    repost = _share(started, alan[1], post_id).json()["id"]
    refused = _share(started, grace[1], repost)
    assert (refused.status_code, refused.json()) == (
        403,
        {"detail": "Only the author's connections can share this post"},
    )
    assert _share(started, grace[1], post_id).status_code == 404  # the original itself stays hidden
    assert _reposts(started) == 1
    assert _share(started, ada[1], repost).status_code == 201  # the author may, from the repost too


def test_a_repost_has_its_own_likes(started, ada, alan, post_id):  # noqa: F811
    repost = _share(started, alan[1], post_id).json()["id"]
    _like(started, ada[1], repost)
    assert _read(started, ada[1], repost).json()["likeCount"] == 1
    assert _read(started, ada[1], post_id).json()["likeCount"] == 0


@pytest.mark.parametrize("gone", ["post", "author"])
def test_a_repost_whose_original_is_gone_is_left_out(started, ada, alan, post_id, gone):  # noqa: F811
    repost = _share(started, alan[1], post_id).json()["id"]
    collection, missing = (POSTS, post_id) if gone == "post" else (USERS, ada[0])
    started.portal.call(started.app.state.db[collection].delete_one, {"_id": ObjectId(missing)})
    assert _feed(started, alan[1]) == []
    assert _read(started, alan[1], repost).status_code == 404
    assert _share(started, alan[1], repost).status_code == 404


def test_a_stranger_cannot_share(started, grace, post_id):  # noqa: F811
    for post in (post_id, str(ObjectId())):
        response = _share(started, grace[1], post)
        assert (response.status_code, response.json()) == (404, {"detail": "Post not found"})
    assert _share(started, grace[1], "not-an-id").status_code == 422
    assert _reposts(started) == 0


def test_an_account_that_is_gone_cannot_share(started, alan, post_id):  # noqa: F811
    started.portal.call(started.app.state.db[USERS].delete_one, {"_id": ObjectId(alan[0])})
    response = _share(started, alan[1], post_id)
    assert (response.status_code, response.json()) == (404, {"detail": "User not found"})
    assert _reposts(started) == 0


def test_shares_and_posts_share_a_rate_limit(started, alan, post_id):  # noqa: F811
    settings = started.app.state.settings
    settings.rate_limit_posts_per_window = 1
    settings.rate_limit_window_seconds = 86_400  # no window boundary in the middle of the test
    assert _post(started, alan[1]).status_code == 201
    assert _share(started, alan[1], post_id).status_code == 429
    assert _reposts(started) == 0


def test_the_repost_index_leaves_normal_posts_alone(started, ada):  # noqa: F811
    index = started.portal.call(started.app.state.db[POSTS].index_information)[ONE_REPOST_INDEX]
    assert index["unique"] is True
    assert [_post(started, ada[1]).status_code for _ in range(2)] == [201, 201]


def test_sharing_needs_a_token(client):
    assert _share(client, {}, str(ObjectId())).status_code == 401


def test_the_share_route_is_in_the_contract():
    contract = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))
    responses = contract["paths"]["/posts/{post_id}/share"]["post"]["responses"]
    assert set(responses) == {"200", "201", "401", "403", "404", "422", "429", "503"}
    for code in ("200", "201"):
        assert responses[code]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Post"}
    assert "sharedFrom" in contract["components"]["schemas"]["Post"]["required"]
