"""Request and response bodies of the posts routes (S3-01)."""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel

from app.users.schemas import ObjectIdStr

POST_MAX_LENGTH = 1000

PostText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=POST_MAX_LENGTH)]


class NewPost(BaseModel):
    """A plain-text post."""

    model_config = ConfigDict(extra="forbid")

    text: PostText = Field(description=f"Trimmed, 1 to {POST_MAX_LENGTH} characters")


class PostAuthor(BaseModel):
    """Who wrote a post, as a post shows it: enough for a name and an avatar, no extra request."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: ObjectIdStr
    first_name: str
    last_name: str
    avatar_url: str | None = None


class OriginalPost(BaseModel):
    """The post a repost points at. No counters: they are on the original itself."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: ObjectIdStr
    author: PostAuthor
    text: str
    created_at: datetime


class Post(BaseModel):
    """A post with its author. The same shape wherever a post appears (``/posts``, the feed of #49)."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: ObjectIdStr
    author: PostAuthor
    text: str
    created_at: datetime
    like_count: int = Field(ge=0)
    comment_count: int = Field(ge=0)
    liked_by_me: bool = Field(description="Whether the caller likes this post")
    shared_from: OriginalPost | None = Field(
        description="The original, when this post is a repost (its own `text` is then empty); null otherwise"
    )


def author_out(author: dict) -> PostAuthor:
    """The author's ``users`` document, as a post or a comment shows it."""
    return PostAuthor(
        id=str(author["_id"]),
        first_name=author["firstName"],
        last_name=author["lastName"],
        avatar_url=author.get("avatarUrl"),
    )


def original_out(doc: dict, author: dict) -> OriginalPost:
    return OriginalPost(id=str(doc["_id"]), author=author_out(author), text=doc["text"], created_at=doc["createdAt"])


def post_out(doc: dict, author: dict, liked_by_me: bool, shared_from: OriginalPost | None = None) -> Post:
    """The stored post and its author's ``users`` document, as the API shows them (ids as strings).

    A post nobody has liked or commented on has no counters stored: they read as 0."""
    return Post(
        id=str(doc["_id"]),
        author=author_out(author),
        text=doc["text"],
        created_at=doc["createdAt"],
        like_count=max(0, doc.get("likeCount", 0)),
        comment_count=max(0, doc.get("commentCount", 0)),
        liked_by_me=liked_by_me,
        shared_from=shared_from,
    )
