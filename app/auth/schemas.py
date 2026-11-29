"""Register request: the profile of app/models/profile.py plus a password."""

from typing import Annotated

from pydantic import Field, StringConstraints

from app.models.profile import StaffProfile, StudentProfile, TeacherProfile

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
