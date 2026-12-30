"""User accounts as returned by the API (camelCase, discriminated by ``userType``).

- ``UserPublic``: what any signed-in user may see about another one (no email)
- ``UserMe``: the caller's own account, with the email
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel

from app.models.profile import HttpUrlStr, NonEmptyStr, UserType

ObjectIdStr = Annotated[str, Field(pattern=r"^[0-9a-f]{24}$", examples=["6b0b8e4c90f036645dc31e47"])]


class _PublicBase(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: ObjectIdStr
    first_name: str
    last_name: str
    bio: str | None = None
    avatar_url: str | None = None


class StudentPublic(_PublicBase):
    user_type: Literal[UserType.STUDENT]
    major: str


class StaffPublic(_PublicBase):
    user_type: Literal[UserType.STAFF]
    admin_role: str


class TeacherPublic(_PublicBase):
    user_type: Literal[UserType.TEACHER]
    speciality: str


class StudentMe(StudentPublic):
    email: EmailStr


class StaffMe(StaffPublic):
    email: EmailStr


class TeacherMe(TeacherPublic):
    email: EmailStr


UserPublic = Annotated[StudentPublic | StaffPublic | TeacherPublic, Field(discriminator="user_type")]
UserMe = Annotated[StudentMe | StaffMe | TeacherMe, Field(discriminator="user_type")]


ConnectionState = Literal["none", "pending_sent", "pending_received", "connected"]


class _ResultBase(BaseModel):
    """One search result: what a result row shows (no email, no bio), and the caller's link with them."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: ObjectIdStr
    first_name: str
    last_name: str
    avatar_url: str | None = None
    connection: ConnectionState = Field(
        description="From the caller's point of view: pending_sent (the caller asked), pending_received "
        "(they asked the caller), connected, or none (never asked, or rejected)"
    )


class StudentResult(_ResultBase):
    user_type: Literal[UserType.STUDENT]
    major: str


class StaffResult(_ResultBase):
    user_type: Literal[UserType.STAFF]
    admin_role: str


class TeacherResult(_ResultBase):
    user_type: Literal[UserType.TEACHER]
    speciality: str


UserSearchResult = Annotated[StudentResult | StaffResult | TeacherResult, Field(discriminator="user_type")]


class SearchPage(BaseModel):
    """Body of ``GET /users``: one page of results. ``nextCursor`` is null on the last page."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    items: list[UserSearchResult]
    next_cursor: str | None = Field(
        description="Pass it as `cursor` to get the next page; null when there is none",
        examples=["eyJuIjoic2FyYSBiZW4gYWxpIiwiaSI6IjZiMGI4ZTRjOTBmMDM2NjQ1ZGMzMWU0NyJ9"],
    )


class Suggestions(BaseModel):
    """Body of ``GET /users/suggestions``: people to connect with, best first."""

    items: list[UserSearchResult]


class ProfileUpdate(BaseModel):
    """Body of ``PATCH /users/me``: only the fields sent change.

    ``email`` and ``userType`` cannot be changed (any unknown field is a 422). Only the
    type-specific field of the caller's own type is accepted (checked against the account).
    ``bio`` and ``avatarUrl`` sent as ``null`` are removed; the other fields cannot be null.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={"examples": [{"bio": "Final-year student, into SRE", "major": "Software Engineering"}]},
    )

    first_name: NonEmptyStr | None = None
    last_name: NonEmptyStr | None = None
    bio: Annotated[str, StringConstraints(max_length=500)] | None = None
    avatar_url: HttpUrlStr | None = None
    major: NonEmptyStr | None = None
    admin_role: NonEmptyStr | None = None
    speciality: NonEmptyStr | None = None

    @model_validator(mode="after")
    def _required_fields_are_not_null(self) -> "ProfileUpdate":
        for name in ("first_name", "last_name", "major", "admin_role", "speciality"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{to_camel(name)} cannot be null")
        return self


class ErrorResponse(BaseModel):
    """Body of every error answered by the API itself (401, 404, 409...); 422 uses FastAPI's format."""

    detail: str = Field(examples=["Email already registered"])
