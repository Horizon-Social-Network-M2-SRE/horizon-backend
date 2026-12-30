# horizon-backend

Horizon social network backend API (Python 3.12+, FastAPI, Pydantic v2, MongoDB, Redis).

## Layout

```
app/
  main.py          create_app(): lifespan (MongoDB + Redis), routers, metrics
  modules.py       registry of feature module routers
  core/            config, db (AsyncMongoClient), redis, health, metrics
  auth/ users/ connections/ posts/ feed/ interactions/   one package per module, router under /<module>
                   (interactions: under /posts/{id}, the post they act on)
  models/          shared Pydantic models (profile)
tests/             module mounting (one case per module), health, metrics, auth
```

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/uvicorn app.main:app --reload
```

| Endpoint        | Purpose                                                   |
|-----------------|-----------------------------------------------------------|
| `/health`       | liveness, no dependencies                                 |
| `/health/ready` | readiness: pings MongoDB and Redis, `503` if one is down  |
| `/metrics`      | Prometheus metrics                                        |
| `/docs`         | OpenAPI UI (http://localhost:8080/api/docs on the Compose stack) |

**Metrics (S2-09).** `/metrics` is served by
[prometheus-fastapi-instrumentator](https://github.com/trallnag/prometheus-fastapi-instrumentator)
(`app/core/metrics.py`). Every request except `/health`, `/health/ready` and `/metrics` is counted in
`http_requests_total{handler,method,status}` and timed in `http_request_duration_seconds{handler,method}`
(buckets 50 ms to 5 s, matching the SLO drafts in horizon-infrastructure). `handler` is the route
template (`/users/{user_id}`), `none` for a path that matches no route; `status` is the exact code
(`401`, `503`), and an unhandled exception counts as `500`. The modules add their own counters
(`auth_login_total`, `users_search_total`, ...). On the Compose stack, Prometheus scrapes it every 15 s.

Behind the gateway, which strips `/api`, the image runs uvicorn with `UVICORN_ROOT_PATH=/api`, so
`/docs` loads `/api/openapi.json` and "Try it out" / "Authorize" call `/api/...`. Run the image with
`-e UVICORN_ROOT_PATH=` to call it directly; `uvicorn` started by hand has no root path.

Configuration (environment or `.env`): `JWT_SECRET` (**required**), `MONGODB_URI` (default `mongodb://localhost:27017`),
`MONGODB_DB` (`horizon`), `REDIS_URL` (`redis://localhost:6379/0`).

## Commit checks

Install the hooks once per clone (they come with the dev extra):

```bash
.venv/bin/pre-commit install      # pre-commit (ruff) and commit-msg hooks
```

| When | Check |
| --- | --- |
| `git commit` (pre-commit) | `ruff check` and `ruff format` on the staged files (ruff 0.17.6, same as CI) |
| `git commit` (commit-msg) | Conventional Commit with the issue number: `feat(auth): add logout endpoint (#12)`, header of at most 100 characters, the issue in the header or in a `Refs: #12` footer |
| Pull request (CI) | `Conventional commits` checks every commit of the pull request; `ci / lint` runs ruff |

Allowed types: `feat`, `fix`, `test`, `refactor`, `docs`, `ci`, `build`, `chore`, `perf`
(rules: docs/process/commits-and-reviews.md in horizon-documentation). Run everything by hand with
`.venv/bin/pre-commit run --all-files`. A rejected message is kept in `.git/COMMIT_EDITMSG`: fix it
with `git commit -e -F .git/COMMIT_EDITMSG`.

## Tests

Tests needing MongoDB or Redis are skipped when they are unreachable (with `REQUIRE_SERVICES=1`, as in
CI, they fail instead). Each one waits up to 15 s for `/health/ready`, since a fresh MongoDB client can
take over 2 s to answer its first ping (#32); once that wait has run out, the remaining tests skip at
once. To run everything:

```bash
docker run -d --rm --name horizon-mongo-test -p 127.0.0.1:27018:27017 mongo:7
docker run -d --rm --name horizon-redis-test -p 127.0.0.1:6380:6379 redis:7
TEST_MONGODB_URI=mongodb://localhost:27018 TEST_REDIS_URL=redis://localhost:6380/15 .venv/bin/pytest
```

## Profiles

`app/models/profile.py` defines the user profile, discriminated by `userType`:

| userType | required type-specific field |
|----------|------------------------------|
| student  | `major`                      |
| staff    | `adminRole`                  |
| teacher  | `speciality`                 |

Fields belonging to another user type are rejected. Use `parse_profile(payload)` to validate.

## API contract

`openapi.json` at the repository root is the contract horizon-web generates its typed client from
(`npm run api:sync` reads it from `main`). Regenerate it in the same commit as any route or schema change:

```bash
.venv/bin/python -m app.export_openapi          # write openapi.json
.venv/bin/python -m app.export_openapi --check  # exit 1 if out of date (a test checks it too)
```

| Route | Body / response | Status |
|-------|-----------------|--------|
| `POST /auth/register` | profile + `password` (8 to 128 characters) → `UserMe` (201) | 409 if the email exists (unique index on the lowercase email) |
| `GET /users/me` | `UserMe`: the caller's account, with the email | 404 if the account no longer exists |
| `PATCH /users/me` | `ProfileUpdate` (only the fields sent change) → `UserMe` | 422 for `email`, `userType`, an unknown field, a null required field, or the type-specific field of another type |
| `GET /users/{id}` | `UserPublic`: another user's profile, without the email | 404 if unknown |
| `GET /users?q&type&limit&cursor` | `SearchPage`: `{items, nextCursor}`, each item a profile without email or bio, plus `connection` | 422 for an empty or 50+ character `q`, an unknown `type`, `limit` outside 1..50, or a cursor not made by the API |
| `GET /users/suggestions?limit` | `{items}`: people to connect with, best first, each the same as a search result with `connection` `none` | 422 for `limit` outside 1..20 (default 5) |
| `POST /connections` | `{userId}` → `Connection`: `{id, requesterId, addresseeId, status, createdAt}` (201), `status` `pending` | 409 if a request between the two is pending (either direction) or they are connected, 404 if the account does not exist, 422 for the caller's own id |
| `POST /connections/{id}/accept`, `.../reject` | → `Connection` with `status` `accepted` or `rejected` and `respondedAt` | 403 for the requester, 404 for a link the caller is not part of (or unknown), 409 if already answered |
| `GET /connections?limit&cursor` | `ConnectionsPage`: `{items, nextCursor}`, the caller's accepted links, newest first; each item is a `Connection` plus `user`, the other person as a search result | 422 for `limit` outside 1..50 or a cursor that is not an id |
| `GET /connections/requests?direction&limit&cursor` | `ConnectionsPage` of pending requests: `received` (default, to answer) or `sent` | same 422s, and for an unknown `direction` |
| `POST /posts` | `{text}` → `Post`: `{id, author: {id, firstName, lastName, avatarUrl}, text, createdAt, likeCount, commentCount, likedByMe, sharedFrom}` (201) | 422 if `text` is missing, empty once trimmed, or over 1000 characters; 404 if the account no longer exists |
| `GET /posts/{id}` | `Post`, for its author and the author's connections | 404 for anyone else, the same as an unknown id (and if the author's account is gone); 422 for an id that is not one |
| `PUT /posts/{id}/like`, `DELETE /posts/{id}/like` | → `LikeState`: `{likeCount, likedByMe}` after the call; both can be repeated safely | 404 for a post the caller may not read, 422 for an id that is not one, 429 past the likes budget |
| `POST /posts/{id}/comments` | `{text}` → `Comment`: `{id, postId, author, text, createdAt}` (201) | 422 if `text` is missing, empty once trimmed, or over 500 characters; 404 for a post the caller may not read; 429, in the same budget as `POST /posts` |
| `GET /posts/{id}/comments?limit&cursor` | `CommentsPage`: `{items, nextCursor}`, oldest first | 422 for `limit` outside 1..50 or a cursor that is not an id; same 404 |
| `DELETE /posts/{id}/comments/{commentId}` | 204 | 403 for anyone but the comment's author; 404 for an unknown comment, or a post the caller may not read |
| `POST /posts/{id}/share` | no body → the repost, a `Post` with `sharedFrom` (201), or the existing one if the caller already shared that post (200) | 404 for a post the caller may not read; 403 for a repost whose original they may not read; 429, in the same budget as `POST /posts` |

**Profile cache (S2-02).** `GET /users/me` and `GET /users/{id}` read `profile:<id>` in Redis
(the `UserMe` JSON, 300 s TTL) and fall back to MongoDB on a miss; the public route drops the email.
`PATCH /users/me` deletes the key, so the next read sees the edit. Unknown ids are not cached.
Metric: `users_profile_cache_total{result="hit|miss|error"}`. Editing the name also updates the search fields.
A cache error (Redis slow, or full) is logged and counted as `error`, and the request goes on
without the cache; an entry that could not be deleted after an edit expires within the TTL.
If Redis cannot be reached at all, protected routes answer **503** with `Retry-After: 5`: sessions
and sign-outs live in Redis, so a token is never accepted unchecked. `avatarUrl` accepts only
`http`/`https` URLs with a host.

**Search fields (S2-03, #28).** `normalize_name` lowercases a name, removes accents, turns
hyphens and apostrophes into spaces and collapses spaces: *Sára Ben-Ali* → `"sara ben ali"`. The
search route applies the same function to `q`, so `Ben-Ali`, `ben ali` and `ben al` all match.
Each account stores, from `search_fields()`:
- `searchKeys`: the normalized name from each word (`["sara ben ali", "ben ali", "ali"]`), multikey
  index `search_keys`. A search is an anchored `^prefix` match on it, so it never scans the collection.
- `searchName`: the normalized full name, the sort order and keyset cursor of the results (plain byte
  comparison then puts *Élodie* before *Zoé*, no collation needed).
- `searchVersion`: the rule that built them (`SEARCH_VERSION`).

They are written at register (password and Google) and on a name edit. At startup, after the indexes,
`fill_search_keys` rebuilds every account whose `searchVersion` is not the current one: accounts from
before S2-03, and all accounts after a rule change. **Changing `normalize_name` or `search_keys`
means bumping `SEARCH_VERSION`**, nothing else. The fill is idempotent and best effort; an account with
a missing name part is indexed on the part it has and logged.

**Search route (S2-03, #28).** `GET /users?q=ben al&type=teacher&limit=20` normalizes `q` like the
stored names and matches it as an escaped, anchored `^prefix` on `searchKeys` (`.*` is searched as those
two characters, never run). A `q` left empty by normalization (`"-"`, spaces) is a 422. Results are
sorted by `searchName` then `_id`; `nextCursor` is the position of the last item (keyset, base64 JSON),
so "show more" never skips or repeats someone when accounts are added between pages, and it is `null` on
the last page. The caller is never a result, and an empty result is `200 {"items": [], "nextCursor": null}`.
`connection` is the caller's link with each person (`none`, `pending_sent`, `pending_received`,
`connected`; `rejected` reads as `none`), read for the whole page in one `$in` on `pairKey`. An account
with an incomplete profile is skipped and logged rather than failing the search.
Metric: `users_search_total{result="results|empty"}`, counted once per search (not per page); latency is
`http_request_duration_seconds{handler="/users"}`.

**Suggestions (#83).** `GET /users/suggestions?limit=5` gives people to connect with before any search, so
a new account is not left with an empty panel. Three sources fill the list in this order, the newest
account first in each: people connected with the caller's connections, the most shared connections
first (counted over the caller's 500 latest accepted links); people of the same type with the same major,
speciality or role (free text, so compared without case or accents: `FIELD_COLLATION` and the `same_*`
indexes); then the newest accounts. The caller and anyone with a link to them are left out, a rejected
link included: search still finds that person, but they are not suggested again. A deleted or incomplete
account is passed over and the next one takes its place. Nothing is cached.

Errors answered by the API are `{"detail": "..."}` (`ErrorResponse`); 422 uses FastAPI's validation format: `{"detail": [{"loc", "msg", "type"}]}`, typed as `HTTPValidationError` on every route of the contract, including the 422s the routes raise themselves (`validation_error()` in `app/core/responses.py` keeps a route's own description and the type; a test fails on an untyped 422).

## Connections

`app/connections/store.py` holds the names search (S2-03) and the connections routes (S2-04, S2-05)
share: the `connections` collection, `ConnectionStatus` (`pending`, `accepted`, `rejected`) and
`pair_key(a, b)`, the two account ids sorted and joined with `:`. `pair_key(a, b) == pair_key(b, a)`,
so a unique index on `pairKey` allows one link per pair in either direction (FR-07). It refuses an id
that is not an ObjectId and the same account twice. A document: `requesterId`, `addresseeId`,
`pairKey`, `status`, `createdAt`.

**Sending a request (S2-04).** `POST /connections` creates a `pending` link from the caller to
`userId`. One link per pair, whoever asked first: a second request in the same direction, a
request back while one is pending, or a request between connected accounts is a 409, with a
message for each case. After a rejection either side may ask again: the same document goes back to
`pending` with the new requester (a rejection reads as `none` in search). Two requests at the
same moment cannot both get in: the unique index `pair_key_unique` on `pairKey` lets one insert
through, and the other answers 409. The index is created at startup in the background, and by
the first request if MongoDB was not ready then.

Metric: `connections_requests_total{result="sent|duplicate"}`.

**Answering and lists (S2-05).** Only the addressee answers, and only once: accept and reject are
one atomic update on `{_id, addresseeId: caller, status: pending}`, so two answers at the same
moment cannot both apply (the second is a 409). The answer sets `respondedAt`; asking again after a
rejection clears it. Someone else's link reads as a 404, so its existence is not revealed. The
lists only ever query the caller's own id: `GET /connections` (accepted, whoever asked) and
`GET /connections/requests` (`received` or `sent`; a rejected request is in neither). Pages are
keyset on the link id, newest first, so "Show more" never skips or repeats a link; a link whose
other account was deleted is left out. The indexes `addressee_status` and `requester_status`
(`{side, status, _id: -1}`) serve every list query without a sort in memory.

Metric: `connections_responses_total{result="accepted|rejected"}` (refused answers are not counted).

**An accept resets both feeds.** The fan-out only brings posts published after the accept, so the
accept deletes `feed:{id}:built` for both users: their next `GET /feed` rebuilds from MongoDB with
the new connection's earlier posts. It runs after the accept is stored. If Redis fails at that
moment the accept still answers 200 (it is stored and can't be answered again); it is logged and
counted in `connections_feed_resets_total{result="ok|error"}`, and those feeds catch up when they expire.

## Posts

**Creating and reading (S3-01, #53).** A post is `{_id, authorId, text, createdAt}` in `posts`
(`app/posts/store.py`, agreed with the feed on #49). `text` is plain text, trimmed, 1 to 1000
characters. `createdAt` is kept to the millisecond, as MongoDB stores it, so the 201 shows exactly
what a later read returns. `GET /posts/{id}` answers the author and the author's accepted connections
(either side asked). Anyone else, including a pending or rejected link and a connection of a
connection, gets the 404 of an unknown post, so the API never says that a post exists. The index
`author_newest` (`authorId 1, createdAt -1, _id -1`) serves the feed rebuild (the newest posts of a
set of authors, merged in index order, no sort in memory) and a profile's own posts. It is created at
startup in the background, and by the first post if MongoDB was not ready then.

**The author (#61).** A `Post` carries `author` (`PostAuthor`: id, first and last name, avatar), read
from `users` at each request, so a name or avatar change shows on every post at once.
`with_authors()` reads the authors of a list of posts in one query (`$in`) and leaves out a post
whose author is gone; the feed (#49) can hydrate its page with it, so a post has one shape
everywhere. In MongoDB a post keeps only `authorId`.

Metric: `posts_created_total`.

## Likes

**One like per user and post (S4-01, #73).** `app/interactions/likes.py`: the `likes` collection holds
`{postId, userId, createdAt}`, and its unique index `one_like_per_user` refuses a second like even when two
requests arrive together. `likeCount` is kept on the post and moved with `$inc` only when a like was really
stored or removed, so a repeated `PUT` or `DELETE` never changes it. A post without the field has 0 likes.
The two writes are not one transaction (MongoDB runs without a replica set locally): an api killed exactly
between them leaves the count one off; the `likes` collection stays the truth.
`likedByMe` is read for a whole page of posts in one query (`with_authors()`). Counters are not
pushed over `/ws` in Sprint 4.

## Comments

**Flat comments, oldest first (S4-02, #73).** `app/interactions/comments.py`: the `comments` collection holds
`{postId, authorId, text, createdAt}`. Pages are keyset on `_id` (index `post_oldest`), so a comment added or
deleted between two pages never makes the next one skip or repeat another. The author is read from `users` at
each request, in one query per page, as for posts. `commentCount` is kept on the post the same way as `likeCount`.
Only its author deletes a comment, also after they lost access to the post. No editing and no replies in Sprint 4.

## Shares

**A repost is a post (S4-03, #76).** It has its own id, author, date and counters, an empty `text`, and
`sharedFromPostId`. It goes through the same fan-out, feed rebuild and live event as any post. `Post.sharedFrom`
is the original (`{id, author, text, createdAt}`), read at each request, never copied; null for a normal post.
Sharing a repost points at the original, so there are no chains. The unique index `one_repost_per_user` keeps one
repost per person and original. A repost whose original, or its author, is gone is left out.
The connections of the person who shares see the original inside the repost, even if they are not connected to its
author; `GET /posts/{id}` of the original still answers them 404. It stops there: only those who may read the
original (its author and their connections) can share it, from the original or from a repost. Anyone else gets a
403, so a post travels one hop beyond its author's connections. Metric: `posts_shared_total`.

## Feed fan-out

**Fan-out on write (S3-02, #55).** After `POST /posts` stores a post, its id goes to the fan-out and
the route answers 201 without waiting. The fan-out adds the post to the Redis feed of the author and of
every accepted connection (`app/feed/fanout.py`), in the format agreed on #49 (`app/feed/keys.py`):
`ZADD feed:{userId} <createdAt ms> <postId>`, trim to the newest 500, then `EXPIRE feed:{userId} 604800 NX`
so a feed created here expires and an active reader's TTL is left alone. It writes to every feed, built
or not, and is idempotent, so a retry leaves one entry. Feeds are written in pipelines of 500.

`FANOUT_MODE` picks where it runs (decision 2):

- `inline` (default): the api runs it after the answer, in the same process. The fallback, and what runs
  until the worker is in every environment.
- `celery`: the api queues the post id on Redis (the broker) and the worker runs it, with retries on a
  Redis or MongoDB outage. Start the worker from the same image and environment:

  ```bash
  celery -A app.worker worker --pool solo --loglevel INFO
  ```

  On SIGTERM the worker finishes its task, then exits. A worker that is killed mid-task leaves the post to
  another worker once the visibility timeout is over (60 s, checked periodically: allow about 90 s).

If the post cannot be queued (broker down), it stays stored, `POST /posts` still answers 201, and the
feeds see it at their next rebuild (S3-03).

Metrics (on the api's `/metrics` in `inline` mode, on the worker's `:9101/metrics` in `celery` mode):

- `feed_fanout_runs_total{result}`:
  - `ok`: the post reached its feeds;
  - `no_post`: the post was deleted in between;
  - `error`: one failed **attempt**, which the worker may retry;
  - `gave_up`: one **post** that reached none of its feeds. In `celery` mode that means its retries
    (5, backoff up to 30 s) ran out, or its error is not an outage; in `inline` mode it is any error.
    Those feeds catch up at their next rebuild. **Alert on `gave_up`, not on `error`.**
- `feed_fanout_duration_seconds` and `feed_fanout_feeds` (feeds written per post).
- On the api: `feed_fanout_not_queued_total`, for posts stored but never handed to the fan-out.
- On the api (always, whatever the fan-out mode): `feed_delivery_seconds`, the time from a post saved
  (its `createdAt`) to its event written on a reader's `/ws` socket, one observation per socket. It is
  the SLI of the 2 s delivery SLO (`horizon-infrastructure/slo/feed.yml`); its buckets include `2.0`.
  It only sees readers with a socket open, which is the SLO's "connected, online reader".
  A push that fails (socket too slow or gone, then closed) is not observed: it is counted in
  `live_events_failed_total{type="feed.post"}` instead, so read the two together. A negative delay
  (clock skew between replicas) is observed as 0 and counted in `feed_delivery_negative_delays_total`.

The worker retries a Redis or MongoDB outage (`RETRYABLE` in `app/worker.py`); any other error is a
bug and is not retried. Both processes export every series from the start, so in `celery` mode the api
shows them at 0. Dashboards and alerts should sum over the jobs, for example
`sum without (job, instance) (rate(feed_fanout_runs_total{result="gave_up"}[5m]))`.

## Feed read

**Read (S3-03, #47).** `GET /feed?limit=20` answers the newest posts of the caller and their accepted
connections, newest first, each a `Post` like `/posts` returns (hydrated with `with_authors`).
`cursor` is the position of the newest item: after a reconnect or a `/ws` resync (S3-04),
`GET /feed?since=<cursor>&limit=20` answers only the posts after it, the oldest of them first in
Redis, shown newest first, with `hasMore: true` while more remain. A `since` that is not a feed cursor
is a 422. A post or author deleted since the fan-out is skipped.

**Older posts (Show more).** Without `since`, the page also carries `older`: the position of its oldest
item, or null when nothing older remains. `GET /feed?before=<older>&limit=20` answers the posts right
before it, newest first, with the next `older`. Positions compare as (`createdAt` ms, post id), so posts
of the same millisecond are neither skipped nor repeated. Paging stops at the 500 posts the Redis feed
keeps. `since` and `before` together, or a `before` that is not a feed cursor, is a 422.

**Cache-aside rebuild.** The feed is read from `feed:{userId}` (format in `app/feed/keys.py`). If
`feed:{userId}:built` is missing, the read first rebuilds the feed from MongoDB: the newest 500 posts
of the caller and their accepted connections (index `author_newest`). The rebuild adds to the sorted
set and never deletes it, so a post fanned out while it runs is kept, then sets the marker. Accepting a
connection deletes the marker of both users (#59, PR #60), so their next read brings in the new connection's
earlier posts. Each read extends both keys to 7 days.

Metric: `feed_read_total{source="cache|rebuilt"}`; latency is
`http_request_duration_seconds{handler="/feed"}` (the feed latency SLO in horizon-infrastructure).

## Live feed

**WebSocket `/ws` with Redis pub/sub (S3-04, decision 7).** A signed-in client opens `/ws` (through the
gateway: `ws://localhost:8080/ws`) and is told about every new post in its feed, whichever api replica
it is connected to (`app/feed/live.py`):

- The fan-out publishes, after each feed write and in the same pipeline, one event on
  `live:user:{userId}`. Each api process subscribes to the channels of the users with a socket open on
  it (one pub/sub connection per process) and forwards the events to their sockets.
- An event is a nudge, not the post:
  `{"type": "feed.post", "postId": "…", "authorId": "…", "createdAt": "2026-12-14T10:00:00.123000Z"}`.
  The client reads the post with `GET /feed?since=<cursor>` (S3-03). A retried fan-out can send the
  same event twice: deduplicate by `postId`.
- `{"type": "resync"}`: this replica lost Redis for a while and events may be missing. Catch up with
  `GET /feed?since=<cursor>`. Same after any reconnect: pub/sub keeps nothing for a closed socket.

**Authentication at the handshake**, like any protected route (valid, unexpired, not signed out). A
browser cannot set headers on a WebSocket, so it sends the access token as a subprotocol, never in the
URL (which ends up in access logs):

```js
new WebSocket("/ws", ["horizon.v1", `bearer.${accessToken}`]);
```

The server answers with the `horizon.v1` subprotocol. Other clients may send `Authorization: Bearer
<token>` instead. A browser never sees the HTTP status of a refused handshake (only close code 1006),
so a refused socket is accepted and closed at once, before anything is subscribed, with a code the
client can act on:

| Close code | Meaning | Client |
|---|---|---|
| `4401` | Missing, invalid or signed-out token, or it expired while open | Refresh the token, reconnect, catch up |
| `1013` | This replica cannot reach Redis | Retry after a few seconds, catch up |
| `1001` | The api is stopping | Reconnect, catch up |

The client sends nothing; a socket that does not read for 5 seconds is closed.

**In the contract (S3-09).** OpenAPI has no WebSocket operations, so `app/feed/events.py` adds them to
`openapi.json`: the events as the schemas `FeedPostEvent`, `ResyncEvent` and their union `LiveEvent`, and
`/ws` (subprotocol, token, close codes) under `x-websocket`. The api builds every event from these models.

Metrics: `live_sockets` (open on this process), `live_handshakes_total{result="ok|unauthorized|unavailable"}`,
`live_events_sent_total{type="feed.post|resync"}`. `feed_delivery_seconds` (post saved to socket push) is #48.

## Rate limiting

**Fixed window, Redis counters (S3-10, #65).** `app/core/ratelimit.py`: one key per identity and
window (`INCR`, `EXPIRE` on the first hit of the window so it clears itself), the same pattern the
feed fan-out already uses for its own TTLs. Past the limit a route answers **429**
`{"detail": "Too many requests, try again later"}` with `Retry-After` (the seconds left in the current window, 1 to its length), before it
touches MongoDB.

| Routes | Identity | Setting | Default |
|---|---|---|---|
| `POST /auth/register`, `POST /auth/login`, `POST /auth/google/signup`, together | client IP (no signed-in user yet) | `RATE_LIMIT_AUTH_PER_WINDOW` | 10 |
| `GET /auth/google/start` | client IP | `RATE_LIMIT_GOOGLE_PER_WINDOW` | 60 |
| `POST /posts`, `POST /posts/{id}/comments` and `POST /posts/{id}/share`, together | signed-in user id | `RATE_LIMIT_POSTS_PER_WINDOW` | 20 |
| `PUT` and `DELETE /posts/{id}/like`, together | signed-in user id | `RATE_LIMIT_LIKES_PER_WINDOW` | 60 |

All share `RATE_LIMIT_WINDOW_SECONDS` (default 60). Register, login and the Google sign-up share one budget per
client: any one of them, or a mix, can exhaust it. A Redis outage here is not "no limit": the shared
handler in `app.core.redis` answers 503 for the same cases as every other route that needs Redis,
fail closed, so an outage never grants unlimited requests. Metric: `rate_limit_rejections_total{route="auth|google|posts|likes"}`.

**Google (#85).** `POST /auth/google/signup` creates an account, so it counts like register; past the limit the
pending sign-up is kept, and the person can send the form again. `/auth/google/start` has a larger budget of its
own, so students behind one address do not block each other or password sign-in. It is a browser navigation: past
the limit it goes back to `/login?error=google_failed`, not to a JSON 429. `/auth/google/callback` has no limit: it
calls Google only with a single-use `state` that `/start` stored, and nobody is refused after giving consent. A
client can keep the states of 10 minutes and use them all at once.

**Decision (S3-13): every attempt counts, successful logins included.** The auth limit exists to stop credential
guessing and signup spam, and the counter runs before the password is checked, so the request is refused before
MongoDB or the hash is touched. Counting only failures would need a second Redis write after the check and would let
a client with one valid account probe other accounts between its own successes. The cost is that many users behind
one address (a campus NAT) share 10 attempts a minute, and the budget is one for register, login and the Google
sign-up together, so a busy NAT also limits sign-ups. That is a deployment setting, not a code change: raise
`RATE_LIMIT_AUTH_PER_WINDOW` for such a site, and make sure the api sees the real client address
(`FORWARDED_ALLOW_IPS`, see horizon-infrastructure). Revisit with real traffic after the Sprint 5 load test.
The 60 s window is fixed (it restarts on the minute), not sliding: a burst split across two windows can send up to
twice the budget in a few seconds, and a short test may see only `401`s. Start such a test just after the minute.

## Container

```bash
docker build -t horizon-backend .
docker run -p 8000:8000 -e JWT_SECRET=... -e MONGODB_URI=... -e REDIS_URL=... horizon-backend
```

Multi-stage image, runs as uid 10001. CI builds it and checks `/health` answers.

## Auth

| Endpoint             | Request                                | Result                                                       |
|----------------------|----------------------------------------|--------------------------------------------------------------|
| `POST /auth/login`   | form `username` (email), `password`    | `{access_token, token_type, expires_in}` (JWT, 15 min) + refresh cookie |
| `POST /auth/refresh` | refresh cookie (sent by the browser)   | new access token + new cookie; the old refresh token stops working |
| `POST /auth/logout`  | bearer token                           | `204`, cookie cleared, session ended, access token refused until it expires |
| `GET /auth/me`       | bearer token                           | `{"id": ...}`                                                |

Errors (all `{"detail": "..."}`, documented in `openapi.json`): login answers **401** on a wrong email or
password; refresh answers **401** when the cookie is missing, unknown, already used or expired (sign in
again); `/auth/me` and the `/users/*` routes answer **401** when the access token is missing, invalid,
expired or signed out (try `/auth/refresh` once, then sign in). Logout never answers 401.
**Redis down (#25).** Sessions, refresh tokens and sign-outs live in Redis, so every route that needs it
(login, refresh, logout, `/auth/me`, `/users/*`, `GET|POST /auth/google/signup`) answers **503**
`{"detail": "Session check unavailable, try again shortly"}` with `Retry-After: 5`, from one shared handler
(`app/core/redis.py`), never a 500 for an outage. It stays fail closed: no token is issued, rotated or accepted.
Only errors that mean Redis cannot serve right now are a 503 (`REDIS_OUTAGE_ERRORS`, #36): unreachable,
timed out, still loading (`LOADING`), a read-only replica (`READONLY`) or full (`OOM`). Any other Redis
error (`WRONGTYPE`, a script error) is a bug in our code and answers a plain 500, so the client does not
retry it and the alert does not point at Redis.
Logout answers 503 too and keeps the cookie: a 204 would say "signed out" while the refresh token works
again once Redis is back, so the client retries. `/auth/google/start` and `/callback` are browser
navigations: they go back to `/login?error=google_failed` instead.

**Google link by email (#34).** The first Google sign-in on an account registered with a password removes
the password and ends every session opened with it. Sessions are ended before the account changes (a
Redis error there leaves the password and `googleSub` unchanged, though some sessions may already be
ended), then again after, with `sessionsRevokePending` set on the account in between. If the second pass
fails, the flag stays and the next Google sign-in ends the sessions before it issues tokens. Known limits:
until that next sign-in, a session opened between the two passes keeps working; and a password login
already past the password check when the account changes is not caught.

**Google picture (#43).** A Google sign-up takes the Google profile picture (`picture` claim, kept only as
an https link of at most 2048 characters) as `avatarUrl`. An account that already exists gets it at its
next Google sign-in if it has no `avatarUrl`. It is offered once per account (`googlePictureOffered`), so
a picture the owner removed does not come back.

- **`JWT_SECRET` is required** (32+ characters); the app refuses to start without it. Never commit it:
  set it in `.env` locally, in Compose, and in the Kubernetes Secret.
  Generate one: `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
- The refresh token is only ever in a cookie: `refresh_token`, `HttpOnly; Secure; SameSite=Strict; Path=/api/auth`.
  The web client calls with `credentials: 'include'`. When calling the API directly (no Traefik `/api` prefix),
  set `REFRESH_COOKIE_PATH=/auth`; over plain http locally, `REFRESH_COOKIE_SECURE=false`.
- Each login is a session (`sid` claim). Redis keys:
  `auth:session:<sid>` -> current refresh hash, `auth:refresh:<sha256>` -> `<user>:<sid>` (7-day TTL),
  `auth:deny:<jti>` (TTL = remaining access token lifetime).
- Users are read from the `users` collection: lowercase `email`, argon2 `passwordHash`
  (`app/auth/security.py`, shared with register).
- Metrics: `auth_login_total{result="success|failure"}`, `auth_refresh_total{result=...}`.
- Protect a route with `claims: CurrentUser` from `app.auth.deps`.
