"""Request and response bodies of the interactions routes (S4-01, S4-02)."""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel

from app.posts.schemas import PostAuthor, author_out
from app.users.schemas import ObjectIdStr

COMMENT_MAX_LENGTH = 500

CommentText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=COMMENT_MAX_LENGTH)]


class LikeState(BaseModel):
    """A post's likes after the call, as `Post` shows them."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    like_count: int = Field(ge=0)
    liked_by_me: bool


class NewComment(BaseModel):
    """A plain-text comment."""

    model_config = ConfigDict(extra="forbid")

    text: CommentText = Field(description=f"Trimmed, 1 to {COMMENT_MAX_LENGTH} characters")


class Comment(BaseModel):
    """A comment with its author, as a post shows its own."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: ObjectIdStr
    post_id: ObjectIdStr
    author: PostAuthor
    text: str
    created_at: datetime


class CommentsPage(BaseModel):
    """One page of a post's comments, oldest first."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    items: list[Comment]
    next_cursor: ObjectIdStr | None = Field(
        description="Pass it as `cursor` to get the next page; null when there is none"
    )


def comment_out(doc: dict, author: dict) -> Comment:
    """The stored comment and its author's ``users`` document, as the API shows them (ids as strings)."""
    return Comment(
        id=str(doc["_id"]),
        post_id=str(doc["postId"]),
        author=author_out(author),
        text=doc["text"],
        created_at=doc["createdAt"],
    )
