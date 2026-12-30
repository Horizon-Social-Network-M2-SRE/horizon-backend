from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, read from environment variables (or a local .env)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Horizon Backend"
    mongodb_uri: str = "mongodb://localhost:27017"
    mongodb_db: str = "horizon"
    redis_url: str = "redis://localhost:6379/0"

    # Fan-out of new posts to the feeds (S3-02, decision 2). "celery": queued on Redis, run by the
    # worker (app.worker). "inline": run by the api itself, the fallback, and the default until the
    # worker runs in every environment.
    fanout_mode: Literal["inline", "celery"] = "inline"
    # Where the worker serves its own /metrics (the api serves its own on /metrics).
    worker_metrics_port: int = 9101

    # Rate limiting (S3-10): a fixed window per Redis counter (app.core.ratelimit). Login,
    # register and the Google sign-up share one budget per client IP (unauthenticated, so there is
    # no user id yet); starting a Google sign-in has its own, larger one, also per IP;
    # posting has its own budget per signed-in user, and so do likes (like and unlike together).
    rate_limit_window_seconds: int = 60
    rate_limit_auth_per_window: int = 10
    rate_limit_google_per_window: int = 60
    rate_limit_posts_per_window: int = 20
    rate_limit_likes_per_window: int = 60

    # Auth. No default on purpose: the repository is public, so a built-in secret would let
    # anyone forge tokens. The app refuses to start without JWT_SECRET (>= 32 chars).
    # Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"
    jwt_secret: SecretStr = Field(min_length=32)
    jwt_algorithm: str = "HS256"
    access_token_ttl_seconds: int = 15 * 60
    refresh_token_ttl_seconds: int = 7 * 24 * 3600

    # Refresh token cookie (plan v6, section 6). The path is the one the browser sees:
    # /api/auth behind Traefik. Set REFRESH_COOKIE_PATH=/auth when calling the API directly.
    refresh_cookie_name: str = "refresh_token"
    refresh_cookie_path: str = "/api/auth"
    refresh_cookie_secure: bool = True

    # Sign in with Google. Off until GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are set.
    # The redirect URI is the one registered on the Google OAuth client, as the browser sees it.
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    google_redirect_uri: str = "http://localhost:8080/api/auth/google/callback"
    # Only verified accounts on these domains may sign in with Google.
    google_allowed_domains: list[str] = ["horizon-tech.tn", "horizon-university.tn"]

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)


@lru_cache
def get_settings() -> Settings:
    return Settings()
