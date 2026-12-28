"""S4-01: like and unlike a post, and the like counters every post shows (#73)."""

import asyncio
import json

import pytest
from bson import ObjectId
from prometheus_client import REGISTRY

from app.export_openapi import OPENAPI_FILE
from app.interactions.likes import LIKES, ONE_LIKE_INDEX, add_like
from app.posts.store import POSTS, with_authors
from tests.test_connections_send import started  # noqa: F401
from tests.test_posts import _link, _post, _read, _stored, ada, alan, grace  # noqa: F401


def _like(client, headers, post_id):
    return client.put(f"/posts/{post_id}/like", headers=headers)


def _unlike(client, headers, post_id):
    return client.delete(f"/posts/{post_id}/like", headers=headers)


def _likes(client):
    return client.portal.call(lambda: client.app.state.db[LIKES].find({}).to_list())


def _state(count, mine):
    return {"likeCount": count, "likedByMe": mine}


def _shown(post):
    return {key: post[key] for key in ("likeCount", "commentCount", "likedByMe")}


@pytest.fixture
def post_id(started, ada, alan):  # noqa: F811
    """A post by ada, who is connected to alan."""
    _link(started, ada, alan, verb="accept")
    return _post(started, ada[1]).json()["id"]


def test_a_new_post_has_no_likes(started, ada, post_id):  # noqa: F811
    created = _post(started, ada[1]).json()
    assert _shown(created) == {"likeCount": 0, "commentCount": 0, "likedByMe": False}
    assert "likeCount" not in _stored(started, created["id"])  # missing means 0, as for the posts before #73


def test_a_like_is_stored_and_counted(started, alan, post_id):  # noqa: F811
    response = _like(started, alan[1], post_id)
    assert response.status_code == 200, response.text
    assert response.json() == _state(1, True)
    (like,) = _likes(started)
    assert set(like) == {"_id", "postId", "userId", "createdAt"}
    assert (like["postId"], like["userId"]) == (ObjectId(post_id), ObjectId(alan[0]))


def test_like_and_unlike_can_be_repeated(started, ada, alan, post_id):  # noqa: F811
    _like(started, ada[1], post_id)  # an author can like their own post
    for _ in range(2):
        assert _like(started, alan[1], post_id).json() == _state(2, True)
    assert len(_likes(started)) == 2
    for _ in range(2):
        response = _unlike(started, alan[1], post_id)
        assert (response.status_code, response.json()) == (200, _state(1, False))
    assert [like["userId"] for like in _likes(started)] == [ObjectId(ada[0])]


def test_unlike_without_a_like_never_goes_below_zero(started, alan, post_id):  # noqa: F811
    assert _unlike(started, alan[1], post_id).json() == _state(0, False)


def test_an_unlike_counted_before_its_like_reads_as_zero(started, ada, alan, post_id):  # noqa: F811
    """Sent together, the unlike's -1 can land first. Nobody gets a 500 meanwhile, and the sum stays right."""
    posts = started.app.state.db[POSTS]
    started.portal.call(posts.update_one, {"_id": ObjectId(post_id)}, {"$set": {"likeCount": -1}})
    assert _unlike(started, alan[1], post_id).json() == _state(0, False)
    assert _read(started, ada[1], post_id).json()["likeCount"] == 0
    started.portal.call(posts.update_one, {"_id": ObjectId(post_id)}, {"$inc": {"likeCount": 1}})
    assert _like(started, alan[1], post_id).json() == _state(1, True)


def test_likes_sent_together_count_once(started, alan, post_id):  # noqa: F811
    """A double click: the unique index, not a read before the write, keeps one like."""

    async def together():
        return await asyncio.gather(*(add_like(started.app, ObjectId(post_id), alan[0]) for _ in range(10)))

    assert sorted(started.portal.call(together)) == [False] * 9 + [True]
    assert len(_likes(started)) == 1


def test_a_post_and_the_feed_show_the_likes_to_each_reader(started, ada, alan, post_id):  # noqa: F811
    other = _post(started, ada[1], "not liked").json()["id"]
    _like(started, alan[1], post_id)
    for headers, mine in ((ada[1], False), (alan[1], True)):
        expected = {"likeCount": 1, "commentCount": 0, "likedByMe": mine}
        assert _shown(_read(started, headers, post_id).json()) == expected
        feed = {item["id"]: item for item in started.get("/feed", headers=headers).json()["items"]}
        assert _shown(feed[post_id]) == expected
        assert _shown(feed[other]) == {"likeCount": 0, "commentCount": 0, "likedByMe": False}


def test_the_readers_likes_are_read_in_one_query(started, ada, monkeypatch):  # noqa: F811
    docs = [_stored(started, _post(started, ada[1]).json()["id"]) for _ in range(3)]
    db = started.app.state.db
    queries = []
    real_find = type(db[LIKES]).find

    def counting_find(collection, *args, **kwargs):
        if collection.name == LIKES:
            queries.append(args)
        return real_find(collection, *args, **kwargs)

    monkeypatch.setattr(type(db[LIKES]), "find", counting_find)
    assert len(started.portal.call(with_authors, db, docs, ada[0])) == 3
    assert len(queries) == 1


@pytest.mark.parametrize("call", [_like, _unlike])
def test_a_stranger_gets_the_404_of_a_missing_post(started, grace, post_id, call):  # noqa: F811
    hidden = call(started, grace[1], post_id)
    missing = call(started, grace[1], str(ObjectId()))
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json() == {"detail": "Post not found"}
    assert _likes(started) == []
    assert "likeCount" not in _stored(started, post_id)


@pytest.mark.parametrize("call", [_like, _unlike])
def test_a_post_id_must_be_an_object_id(started, ada, call):  # noqa: F811
    assert call(started, ada[1], "not-an-id").status_code == 422


@pytest.mark.parametrize("call", [_like, _unlike])
def test_likes_need_a_token(client, call):
    assert call(client, {}, str(ObjectId())).status_code == 401


def test_the_first_like_creates_the_index_if_startup_could_not(started, alan, post_id):  # noqa: F811
    likes = started.app.state.db[LIKES]
    started.portal.call(likes.drop)
    started.app.state.like_indexes_ready = False
    assert _like(started, alan[1], post_id).status_code == 200
    index = started.portal.call(likes.index_information)[ONE_LIKE_INDEX]
    assert index["key"] == [("postId", 1), ("userId", 1)]
    assert index["unique"] is True


def test_likes_have_their_own_rate_limit(started, ada, alan, post_id):  # noqa: F811
    """Like and unlike share it, per user, and posting is not affected."""

    def rejected():
        return REGISTRY.get_sample_value("rate_limit_rejections_total", {"route": "likes"}) or 0

    settings = started.app.state.settings
    settings.rate_limit_likes_per_window = 2
    settings.rate_limit_window_seconds = 86_400  # no window boundary in the middle of the test
    before = rejected()
    assert _like(started, alan[1], post_id).status_code == 200
    assert _unlike(started, alan[1], post_id).status_code == 200
    refused = _like(started, alan[1], post_id)
    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) > 0
    assert rejected() == before + 1
    assert _likes(started) == []
    assert _like(started, ada[1], post_id).status_code == 200  # someone else's budget
    assert _post(started, alan[1]).status_code == 201


def test_redis_down_on_a_like_answers_503(started, alan, post_id, redis_down):  # noqa: F811
    assert _like(started, alan[1], post_id).status_code == 503


@pytest.mark.parametrize("method", ["put", "delete"])
def test_the_like_routes_are_in_the_contract(method):
    contract = json.loads(OPENAPI_FILE.read_text(encoding="utf-8"))
    responses = contract["paths"]["/posts/{post_id}/like"][method]["responses"]
    body = {code: answer["content"]["application/json"]["schema"]["$ref"] for code, answer in responses.items()}
    error = "#/components/schemas/ErrorResponse"
    assert body == {
        "200": "#/components/schemas/LikeState",
        "422": "#/components/schemas/HTTPValidationError",
        **dict.fromkeys(("401", "404", "429", "503"), error),
    }
    assert {"likeCount", "commentCount", "likedByMe"} <= set(contract["components"]["schemas"]["Post"]["required"])
