This document is the full REST API reference for RecipeMate. Base URL: `https://api.recipemate.app/v1`.

## Authentication

All endpoints require `Authorization: Bearer <JWT>`. Tokens are issued by Amazon Cognito. Example header:

```
Authorization: Bearer eyJhbGciOiJSUzI1NiJ9...
```

## Error Codes

| Code | Meaning |
| --- | --- |
| 200 | OK |
| 201 | Created |
| 204 | No Content |
| 400 | Bad Request — validation error; body contains `{"error": "..."}` |
| 401 | Unauthorized — missing or invalid JWT |
| 403 | Forbidden — authenticated but not the resource owner |
| 404 | Not Found |
| 422 | Unprocessable Entity — valid request that fails business rules |
| 500 | Internal Server Error |

## Recipes

### GET /recipes

Auth required. List the authenticated user's recipes with pagination.

Query params:

- `limit` (integer, default 20, max 100)
- `offset` (integer, default 0)

Response: `{"recipes": [...], "total": int}` — each item: `id`, `title`, `thumbnail_url`, `total_time_min`, `cook_count`, `avg_rating`, `tags`, `created_at`.

### POST /recipes

Auth required. Create a recipe (manual entry, no image required).

Request body (JSON):

- `title` (string, required)
- `description` (string)
- `prep_time_min` (int)
- `cook_time_min` (int)
- `total_time_min` (int)
- `servings` (int)
- `origin` (one of: `instagram` | `web` | `cookbook` | `manual` | `ios_share`)
- `source_url` (string)
- `source_citation` (string)

Response: full recipe object (201).

### GET /recipes/{id}

Auth required. Get full recipe with ingredients, tools, instructions, tags, and `cook_summary` `{cook_count, avg_rating}`.

### PATCH /recipes/{id}

Auth required. Partial update. Same fields as POST, all optional.

Response: updated full recipe object.

### DELETE /recipes/{id}

Auth required. Soft-delete (sets `deleted_at`). Returns 204.

## Image Upload

### POST /recipes/upload

Auth required. Generate a presigned S3 PUT URL.

Request body: `{"filename": "photo.jpg", "content_type": "image/jpeg"}`

Response: `{"upload_url": "https://...", "s3_key": "uploads/uuid/photo.jpg"}` — URL expires in 15 min.

Supported types: `image/jpeg`, `image/png`, `image/heic`, `application/pdf`. Max 20 MB.

### POST /recipes/extract

Auth required. Trigger async extraction for an already-uploaded image.

Request body: `{"s3_key": "uploads/uuid/photo.jpg", "origin": "instagram", "source_url": "optional"}`

Response: `{"recipe_id": "<uuid>", "extraction_status": "pending"}` (201).

Rate limited per user (OR-5): a throttled request returns `429` with a
`Retry-After` header (seconds to wait) and `{"error": ...}`, and creates no
recipe row and enqueues no extraction job. Default limit is 10 requests per 60 s
per user (`RATE_LIMIT_EXTRACT_MAX` / `RATE_LIMIT_EXTRACT_WINDOW_SECONDS`, see
`docs/configuration.md`). The limiter fails open if Redis is unavailable; the
edge AWS WAF rate-based rule is the backstop.

### GET /recipes/{id}/extraction-status

Auth required. Poll extraction progress.

Response: `{"extraction_status": "pending|processing|complete|failed"}`

## Tags

Tags are a globally shared pool keyed by name: `tags.name` is unique, so a given
label (e.g. `Italian`) is one row reused across every user and recipe that
applies it. Tag names are stored with surrounding whitespace stripped and case
preserved, so `Italian` and `italian` are distinct tags.

Tags also appear embedded in recipe responses: `GET /recipes/{id}` returns a
`tags` array of name strings, and each card in `GET /recipes` / `GET /search`
carries the same `tags` field.

### POST /recipes/{id}/tags

Auth required. Add a tag to a recipe. Creates the global tag if it does not
already exist; an existing tag (even one only used by another user) is reused.

Request body: `{"name": "Italian"}` — `name` required, non-empty after
stripping, max 100 characters.

Response: tag object `{"id": "<uuid>", "name": "Italian"}`.

- `201` when the association is newly created.
- `200` when the recipe already carries the tag (idempotent — no duplicate
  association is created).
- `400` on a missing/empty/over-long `name` or an unknown field.
- `403` if the recipe is owned by another user; `404` if it is missing or
  soft-deleted.

### DELETE /recipes/{id}/tags/{tag_id}

Auth required. Remove a tag from a recipe. This deletes only the association
between the recipe and the tag — the global tag row is left intact because
other recipes may still use it.

- `204` when the association is removed.
- `404` if the recipe does not carry that tag.
- `403` if the recipe is owned by another user; `404` if it is missing or
  soft-deleted.

### GET /tags

Auth required. List the distinct tags used by the current user, for
autocomplete. Returns only the tags attached to the caller's own,
non-soft-deleted recipes (not every tag globally), ordered by name.

Response: `{"tags": [{"id": "<uuid>", "name": "Italian"}, ...]}`.

## Cook Logs

### GET /recipes/{id}/cooks

Auth required. List cook logs reverse-chronological.

Response: `{"cooks": [{id, cooked_at, notes, rating, photo_url, created_at}]}`

### POST /recipes/{id}/cooks

Auth required. Add a cook log.

Request body:

- `cooked_at` (date `YYYY-MM-DD`, required)
- `notes` (string)
- `rating` (int 1-5)
- `photo_s3_key` (string)

Response: cook log object (201). Updates `cook_count` and `avg_rating` on parent recipe.

### PATCH /recipes/{id}/cooks/{cook_id}

Auth required. Update notes, rating, or photo.

Response: updated cook log object.

### DELETE /recipes/{id}/cooks/{cook_id}

Auth required. Delete cook log. Updates `cook_count` and `avg_rating`. Returns 204.

## Search

### GET /search

Auth required. Heuristic filter search. All params optional and combinable (AND logic).

| Param | Type | Example | Notes |
| --- | --- | --- | --- |
| `ingredient` | string (repeatable) | `?ingredient=chicken&ingredient=garlic` | Recipes must contain ALL listed ingredients |
| `max_time` | integer (minutes) | `?max_time=30` | Filters by `total_time_min` |
| `tag` | string (repeatable) | `?tag=Italian&tag=vegetarian` | Recipes must have ALL listed tags |
| `tool` | string (repeatable) | `?tool=cast+iron` | Recipes must require ALL listed tools |
| `q` | string | `?q=pasta` | Case-insensitive title text search |
| `sort` | string | `?sort=newest` | `newest` \| `oldest` \| `most_cooked` \| `highest_rated` |
| `limit` | integer | `?limit=20` | Default 20, max 100 |
| `offset` | integer | `?offset=0` | For pagination |

Response: `{"recipes": [...], "total": int}` — same recipe card shape as GET /recipes.

### POST /search/llm

Auth required. Natural-language search via GPT-4. Results cached 5 min in Redis.

Request body: `{"query": "I have chicken thighs, garlic, and a lemon"}`

Response: `{"recipes": [{id, title, thumbnail_url, match_explanation, ...}]}`

Falls back to heuristic search if LLM call fails.

Rate limited per user (OR-5): a throttled request returns `429` with a
`Retry-After` header (seconds to wait) and `{"error": ...}`, checked before the
LLM call so an over-limit request incurs no OpenAI spend. Default limit is 20
requests per 60 s per user (`RATE_LIMIT_LLM_SEARCH_MAX` /
`RATE_LIMIT_LLM_SEARCH_WINDOW_SECONDS`, see `docs/configuration.md`). The
limiter fails open if Redis is unavailable; the edge AWS WAF rate-based rule is
the backstop.

## System

### GET /health

No auth required. Liveness check.

Response: `{"status": "ok"}` (200).

## Devices

Device registration backs APNs push notifications for the future iOS app
(TASK-5.1 / TASK-8.10): once a token is registered here, the extraction
Lambda's existing completion notification can be routed to that device via
SNS. There is one registration per `(user, platform)` — `"ios"` is the only
supported `platform` today.

### POST /devices

Auth required. Register (or refresh) the caller's device token for a
platform.

Request body:

- `apns_token` (string, required, 1-512 chars)
- `platform` (string, optional, default `"ios"` — currently the only
  accepted value)

Response: device object `{"id", "platform", "apns_token", "created_at",
"updated_at"}`.

- `201` when this is a new registration for the caller+platform.
- `200` when the caller already had a token on file for that platform — the
  stored `apns_token` is **updated in place** (this is how token
  refresh/rotation is implemented; there is no separate refresh endpoint).
- `400` on a missing/empty/over-long `apns_token`, an unsupported
  `platform`, or an unknown field.
- `401` if unauthenticated.

### DELETE /devices

Auth required. Deregister the caller's device token for a platform.

Request body (optional):

- `platform` (string, optional, default `"ios"`)

Response: empty body.

- `204` whether or not a registration existed for that platform — deregister
  is idempotent, since there is no per-device id in the URL for a client to
  get wrong.
- `400` on an unsupported `platform` or an unknown field.
- `401` if unauthenticated.

