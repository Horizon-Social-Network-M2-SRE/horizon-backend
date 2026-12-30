import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from app.auth.google import GoogleOAuth
from app.connections.store import ensure_connection_indexes_at_startup
from app.core.config import Settings, get_settings
from app.core.db import create_mongo_client
from app.core.health import router as health_router
from app.core.metrics import setup_metrics
from app.core.redis import create_redis, install_redis_error_handler
from app.feed.events import document_live_feed
from app.feed.fanout import create_fan_out
from app.feed.live import LiveHub
from app.feed.live import router as live_router
from app.interactions.comments import ensure_comment_indexes_at_startup
from app.interactions.likes import ensure_like_indexes_at_startup
from app.modules import MODULE_ROUTERS
from app.posts.store import ensure_post_indexes_at_startup
from app.users.store import ensure_user_indexes_at_startup

# Version of the API contract (openapi.json): 2 = posts, feed and the /ws events (S3-09); 2.1 = likes (S4-01);
# 2.2 = comments (S4-02); 2.4 = share (S4-03); 2.5 = older feed pages, GET /feed?before= (S4-B1; planned as
# 2.3, merged after the share, so it takes the next number and the version never goes back).
API_VERSION = "2.6.0"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    mongo = create_mongo_client(settings.mongodb_uri)
    redis = create_redis(settings.redis_url)
    app.state.mongo = mongo
    app.state.db = mongo[settings.mongodb_db]
    app.state.redis = redis
    app.state.fanout = create_fan_out(app, settings.fanout_mode, settings.redis_url)
    app.state.live = LiveHub(redis)
    app.state.user_indexes_ready = False
    indexes = asyncio.create_task(ensure_user_indexes_at_startup(app))
    app.state.users_startup_task = indexes  # awaited by tests that must not race it
    app.state.connection_indexes_ready = False
    connection_indexes = asyncio.create_task(ensure_connection_indexes_at_startup(app))
    app.state.connections_startup_task = connection_indexes
    app.state.post_indexes_ready = False
    post_indexes = asyncio.create_task(ensure_post_indexes_at_startup(app))
    app.state.posts_startup_task = post_indexes
    app.state.like_indexes_ready = False
    like_indexes = asyncio.create_task(ensure_like_indexes_at_startup(app))
    app.state.likes_startup_task = like_indexes
    app.state.comment_indexes_ready = False
    comment_indexes = asyncio.create_task(ensure_comment_indexes_at_startup(app))
    app.state.comments_startup_task = comment_indexes
    try:
        yield
    finally:
        for task in (indexes, connection_indexes, post_indexes, like_indexes, comment_indexes):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await app.state.fanout.close()
        await app.state.live.close()
        await redis.aclose()
        await mongo.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title=settings.app_name, version=API_VERSION, lifespan=lifespan)
    app.state.settings = settings
    app.state.google = (
        GoogleOAuth(
            settings.google_client_id or "",
            settings.google_client_secret.get_secret_value() if settings.google_client_secret else "",
            settings.google_redirect_uri,
            settings.google_allowed_domains,
        )
        if settings.google_enabled
        else None
    )
    app.include_router(health_router)
    app.include_router(live_router)  # /ws (S3-04): at the root, where the gateway sends WebSockets
    for router in MODULE_ROUTERS:
        app.include_router(router)
    document_live_feed(app)
    install_redis_error_handler(app)
    setup_metrics(app)
    return app


app = create_app()
