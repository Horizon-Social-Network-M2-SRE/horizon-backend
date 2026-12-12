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


class Post(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: ObjectIdStr
    author_id: ObjectIdStr
    text: str
    created_at: datetime


def post_out(doc: dict) -> Post:
    """The stored document as the API shows it (ids as strings)."""
    return Post(id=str(doc["_id"]), author_id=str(doc["authorId"]), text=doc["text"], created_at=doc["createdAt"])
