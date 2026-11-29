"""User accounts as returned by the API (camelCase, discriminated by ``userType``).

- ``UserPublic``: what any signed-in user may see about another one (no email)
- ``UserMe``: the caller's own account, with the email
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field
from pydantic.alias_generators import to_camel

from app.models.profile import UserType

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


class ErrorResponse(BaseModel):
    """Body of every error answered by the API itself (401, 404, 409...); 422 uses FastAPI's format."""

    detail: str = Field(examples=["Email already registered"])
