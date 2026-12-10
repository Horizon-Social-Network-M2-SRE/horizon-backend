import logging
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.auth.tokens import AccessClaims, InvalidTokenError, decode_access_token, is_access_token_revoked
from app.core.redis import get_redis

# Relative on purpose: Swagger UI resolves it against the /docs page, so "Authorize" posts to
# /api/auth/login behind the gateway and to /auth/login when the API is called directly.
_TOKEN_URL = "auth/login"
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=_TOKEN_URL)
# Same scheme, but the token may be missing (logout also works from the refresh cookie).
optional_bearer_token = OAuth2PasswordBearer(tokenUrl=_TOKEN_URL, auto_error=False)

logger = logging.getLogger(__name__)

# Sessions and sign-outs live in Redis: without it a token cannot be checked. The request is
# refused (fail closed: a signed-out token must not work again), with a 503 the client can
# retry instead of an unhandled 500.
_SESSION_CHECK_UNAVAILABLE = HTTPException(
    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    detail="Session check unavailable, try again shortly",
    headers={"Retry-After": "5"},
)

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
    try:
        revoked = await is_access_token_revoked(redis, claims)
    except RedisError as exc:
        logger.warning("session check failed, Redis unavailable: %r", exc)
        raise _SESSION_CHECK_UNAVAILABLE
    if revoked:
        raise _UNAUTHORIZED
    return claims


CurrentUser = Annotated[AccessClaims, Depends(get_access_claims)]
