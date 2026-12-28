"""interactions module: likes (S4-01), comments (S4-02) and shares (S4-03) of a post. The routes are under the post they act on."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pymongo.asynchronous.database import AsyncDatabase
from redis.asyncio import Redis

from app.auth.deps import REDIS_UNAVAILABLE, CurrentUser
from app.core.db import get_db
from app.core.ratelimit import RATE_LIMITED, enforce
from app.core.redis import get_redis
from app.core.responses import validation_error
from app.feed.fanout import queue_fan_out
from app.interactions.comments import add_comment, find_comment, list_comments, remove_comment
from app.interactions.likes import add_like, remove_like
from app.interactions.schemas import Comment, CommentsPage, LikeState, NewComment, comment_out
from app.posts.metrics import SHARED
from app.posts.router import publish_rate_limit
from app.posts.schemas import Post
from app.posts.store import change_count, create_repost, find_author, find_visible_post, with_authors
from app.users.schemas import ErrorResponse, ObjectIdStr

router = APIRouter(
    prefix="/posts",
    tags=["interactions"],
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse, "description": "Missing or invalid token"},
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "No post with this id that the caller may read (only its author and their connections)",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error("The id is not a post id"),
        **REDIS_UNAVAILABLE,
    },
)

Db = Annotated[AsyncDatabase, Depends(get_db)]


async def _like_rate_limit(request: Request, claims: CurrentUser, redis: Annotated[Redis, Depends(get_redis)]) -> None:
    """Likes and unlikes share a budget per signed-in user, apart from the one for posting: liking
    many posts must not stop someone from publishing."""
    settings = request.app.state.settings
    await enforce(
        redis, "likes", claims.user_id, settings.rate_limit_window_seconds, settings.rate_limit_likes_per_window
    )


async def _readable_post(post_id: ObjectIdStr, claims: CurrentUser, db: Db) -> dict[str, Any]:
    post = await find_visible_post(db, claims.user_id, post_id)
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    return post


# The limit is checked first (route dependencies run before the parameters), so a 429 costs no MongoDB read.
ReadablePost = Annotated[dict[str, Any], Depends(_readable_post)]
LIKE_LIMIT: dict[str, Any] = {"responses": RATE_LIMITED, "dependencies": [Depends(_like_rate_limit)]}


@router.put("/{post_id}/like", response_model=LikeState, **LIKE_LIMIT)
async def like(post: ReadablePost, claims: CurrentUser, request: Request, db: Db) -> LikeState:
    """Like a post. Liking it again changes nothing and answers the same."""
    added = await add_like(request.app, post["_id"], claims.user_id)
    return LikeState(like_count=await change_count(db, post["_id"], "likeCount", int(added)), liked_by_me=True)


@router.delete("/{post_id}/like", response_model=LikeState, **LIKE_LIMIT)
async def unlike(post: ReadablePost, claims: CurrentUser, db: Db) -> LikeState:
    """Remove the caller's like. Without one, nothing changes and the answer is the same."""
    removed = await remove_like(db, post["_id"], claims.user_id)
    return LikeState(like_count=await change_count(db, post["_id"], "likeCount", -int(removed)), liked_by_me=False)


@router.post(
    "/{post_id}/comments",
    status_code=status.HTTP_201_CREATED,
    response_model=Comment,
    responses={
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error(
            "The id is not a post id, or text is missing, empty once trimmed, or over 500 characters"
        ),
        **RATE_LIMITED,
    },
    dependencies=[Depends(publish_rate_limit)],
)
async def comment(post: ReadablePost, body: NewComment, claims: CurrentUser, request: Request, db: Db) -> Comment:
    """Comment on a post, in plain text. Counts in the same budget as publishing a post."""
    author = await find_author(db, claims.user_id)  # a token can outlive its account, as in POST /posts
    if author is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    doc = await add_comment(request.app, post["_id"], author["_id"], body.text)
    await change_count(db, post["_id"], "commentCount", 1)
    return comment_out(doc, author)


@router.get(
    "/{post_id}/comments",
    response_model=CommentsPage,
    responses={
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error(
            "The id is not a post id, limit outside 1..50, or a cursor that is not an id"
        )
    },
)
async def comments(
    post: ReadablePost,
    db: Db,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: Annotated[ObjectIdStr | None, Query(description="`nextCursor` of the previous page")] = None,
) -> CommentsPage:
    """A post's comments, oldest first."""
    return await list_comments(db, post["_id"], limit, cursor)


@router.delete(
    "/{post_id}/comments/{comment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_403_FORBIDDEN: {"model": ErrorResponse, "description": "The caller did not write this comment"},
        status.HTTP_404_NOT_FOUND: {
            "model": ErrorResponse,
            "description": "No comment with this id on this post, or on a post the caller may not read",
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: validation_error("One of the ids is not an id"),
    },
)
async def delete_comment(post_id: ObjectIdStr, comment_id: ObjectIdStr, claims: CurrentUser, db: Db) -> None:
    """Delete the caller's own comment. Still allowed once they can no longer read the post: a
    connection that ended must not lock someone's words in."""
    found = await find_comment(db, post_id, comment_id)
    if found is not None and str(found["authorId"]) != claims.user_id:
        if await find_visible_post(db, claims.user_id, post_id) is not None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only its author can delete a comment")
        found = None  # nobody learns that a post they cannot read has comments
    if found is None or not await remove_comment(db, found["_id"]):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")
    await change_count(db, found["postId"], "commentCount", -1)


@router.post(
    "/{post_id}/share",
    status_code=status.HTTP_201_CREATED,
    response_model=Post,
    responses={
        status.HTTP_200_OK: {"model": Post, "description": "Already shared by the caller: the existing repost"},
        status.HTTP_403_FORBIDDEN: {
            "model": ErrorResponse,
            "description": "A repost whose original the caller may not read: only its author and their connections "
            "can share it",
        },
        **RATE_LIMITED,
    },
    dependencies=[Depends(publish_rate_limit)],
)
async def share(post: ReadablePost, claims: CurrentUser, request: Request, response: Response, db: Db) -> Post:
    """Share a post as a simple repost, with no text of its own. It reaches the feeds like any post, and
    the caller's connections see the original in it. Sharing a repost shares its original, for those who may
    read that original: a post travels one hop beyond its author's connections, never further."""
    if await find_author(db, claims.user_id) is None:  # a token can outlive its account
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if not await with_authors(db, [post], claims.user_id):  # the original or its author is gone
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    original_id = post.get("sharedFromPostId", post["_id"])
    if original_id != post["_id"] and await find_visible_post(db, claims.user_id, str(original_id)) is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Only the author's connections can share this post"
        )
    doc, created = await create_repost(request.app, claims.user_id, post)
    if created:
        SHARED.inc()
        await queue_fan_out(request.app, str(doc["_id"]))
    else:
        response.status_code = status.HTTP_200_OK
    (repost,) = await with_authors(db, [doc], claims.user_id)
    return repost
