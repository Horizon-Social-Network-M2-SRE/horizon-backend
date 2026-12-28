"""Response bodies of the interactions routes (S4-01)."""

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class LikeState(BaseModel):
    """A post's likes after the call, as `Post` shows them."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    like_count: int = Field(ge=0)
    liked_by_me: bool
