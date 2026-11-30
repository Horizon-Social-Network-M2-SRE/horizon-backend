"""Register request: the profile of app/models/profile.py plus a password; Google sign-up."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel

from app.models.profile import NonEmptyStr, StaffProfile, StudentProfile, TeacherProfile, UserType

# Same minimum as the web form. Never stripped: spaces are part of the password.
# The maximum bounds the argon2 work an anonymous request can cause.
Password = Annotated[str, StringConstraints(strip_whitespace=False, min_length=8, max_length=128)]


class StudentRegister(StudentProfile):
    password: Password


class StaffRegister(StaffProfile):
    password: Password


class TeacherRegister(TeacherProfile):
    password: Password


RegisterRequest = Annotated[
    StudentRegister | StaffRegister | TeacherRegister,
    Field(discriminator="user_type"),
]


# Sign up with Google: Google gives the email and name, the person adds their role and its field.
class _GoogleSignupBase(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", str_strip_whitespace=True
    )

    first_name: NonEmptyStr
    last_name: NonEmptyStr


class StudentGoogleSignup(_GoogleSignupBase):
    user_type: Literal[UserType.STUDENT]
    major: NonEmptyStr


class StaffGoogleSignup(_GoogleSignupBase):
    user_type: Literal[UserType.STAFF]
    admin_role: NonEmptyStr


class TeacherGoogleSignup(_GoogleSignupBase):
    user_type: Literal[UserType.TEACHER]
    speciality: NonEmptyStr


GoogleSignupRequest = Annotated[
    StudentGoogleSignup | StaffGoogleSignup | TeacherGoogleSignup,
    Field(discriminator="user_type"),
]


class GoogleSignupPending(BaseModel):
    """What Google told us about a person who has no account yet (shown on the profile step)."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    email: str
    first_name: str
    last_name: str


class GoogleStatus(BaseModel):
    enabled: bool
