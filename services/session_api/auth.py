import os
from hmac import compare_digest
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials

basic = HTTPBasic(auto_error=False)


def configured_users() -> tuple[tuple[str, bytes, bytes], ...]:
    users = []
    for number in (1, 2):
        username = os.environ.get(f"TEST_USER_{number}_USERNAME", "")
        password = os.environ.get(f"TEST_USER_{number}_PASSWORD", "")
        if username or password:
            if (
                not username
                or not password
                or not (username + password).isascii()
                or ":" in username
            ):
                raise RuntimeError("Invalid test-user configuration")
            users.append((f"user-{number}", username.encode(), password.encode()))
    if users and (len(users) != 2 or users[0][1] == users[1][1]):
        raise RuntimeError("Configure two distinct test users")
    return tuple(users)


def authenticated_owner(
    request: Request, credentials: Annotated[HTTPBasicCredentials | None, Depends(basic)]
) -> str:
    if credentials is not None:
        username, password = credentials.username.encode(), credentials.password.encode()
        for owner, expected_user, expected_password in request.app.state.users:
            user_matches = compare_digest(username, expected_user)
            password_matches = compare_digest(password, expected_password)
            if user_matches and password_matches:
                return owner
    raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Basic"})
