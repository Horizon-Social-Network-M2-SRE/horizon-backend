from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from redis.asyncio import Redis

from app.auth.tokens import AccessClaims, InvalidTokenError, decode_access_token, is_access_token_revoked
from app.core.redis import get_redis
from app.users.schemas import ErrorResponse

# Relative on purpose: Swagger UI resolves it against the /docs page, so "Authorize" posts to
# /api/auth/login behind the gateway and to /auth/login when the API is called directly.
_TOKEN_URL = "auth/login"
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=_TOKEN_URL)
# Same scheme, but the token may be missing (logout also works from the refresh cookie).
optional_bearer_token = OAuth2PasswordBearer(tokenUrl=_TOKEN_URL, auto_error=False)

# For the OpenAPI contract of every route that needs Redis. The answer itself comes from the
# shared handler in app.core.redis (fail closed: no token is issued, rotated or accepted).
REDIS_UNAVAILABLE: dict[int | str, dict[str, Any]] = {
    status.HTTP_503_SERVICE_UNAVAILABLE: {
        "model": ErrorResponse,
        "description": "Sessions store (Redis) unavailable: retry after the Retry-After delay",
    }
}

_UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Invalid or expired token",
    headers={"WWW-Authenticate": "Bearer"},
)


async def get_access_claims(
    request: Request,
    token: Annotated[str, Depends(oauth2_scheme)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> AccessClaims:
    """Valid, unexpired and not signed out. Use as the dependency for protected routes."""
    try:
        claims = decode_access_token(token, request.app.state.settings)
    except InvalidTokenError:
        raise _UNAUTHORIZED
    # A RedisError here answers 503 (app.core.redis): a signed-out token must not work again.
    if await is_access_token_revoked(redis, claims):
        raise _UNAUTHORIZED
    return claims


CurrentUser = Annotated[AccessClaims, Depends(get_access_claims)]
