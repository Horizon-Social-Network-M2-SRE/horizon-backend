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


class Post(BaseModel):
    """A post with its author. The same shape wherever a post appears (``/posts``, the feed of #49)."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: ObjectIdStr
    author: PostAuthor
    text: str
    created_at: datetime


def post_out(doc: dict, author: dict) -> Post:
    """The stored post and its author's ``users`` document, as the API shows them (ids as strings)."""
    return Post(
        id=str(doc["_id"]),
        author=PostAuthor(
            id=str(author["_id"]),
            first_name=author["firstName"],
            last_name=author["lastName"],
            avatar_url=author.get("avatarUrl"),
        ),
        text=doc["text"],
        created_at=doc["createdAt"],
    )
