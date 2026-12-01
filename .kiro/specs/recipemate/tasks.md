# RecipeMate Implementation Tasks

## Overview

Tasks are ordered by dependency. Complete foundational work (infra, auth, data model) before feature layers. Each task includes a definition of done.

---

## Phase 1: Foundation

### TASK-1.1 — Project Scaffold
Set up the Python/Flask project structure with Docker support.

- [x] Initialize git repo in `recipemate/`
- [x] Create Flask app factory in `app/__init__.py`
- [x] Add environment-based config (`app/config.py`) for local/staging/prod
- [x] Create `Dockerfile` and `docker-compose.yml` with Flask + Postgres + Redis + LocalStack
- [x] Add `requirements.txt` with pinned versions: Flask, SQLAlchemy, Alembic, psycopg2, boto3, pydantic, pytest
- [x] Add `.env.example` documenting all required environment variables
- [x] Verify `docker-compose up` starts all services cleanly

**Done when:** `docker-compose up` runs the app at `localhost:5000` with a `GET /health` returning 200.

---

### TASK-1.2 — Database Schema and Migrations
Create all tables via Alembic migrations.

- [x] Configure Alembic with `migrations/env.py`
- [x] Create migration for `users` table
- [x] Create migration for `recipes` table with all columns including `origin`, `source_url`, `source_citation`, `extraction_status`
- [x] Create migration for `ingredients`, `tools`, `instructions` tables
- [x] Create migration for `tags` and `recipe_tags` tables
- [x] Create migration for `cook_logs` table
- [x] Add DB indexes: `recipes.user_id`, `ingredients.recipe_id`, `cook_logs.recipe_id`
- [x] Define SQLAlchemy models in `app/models/`

**Done when:** All migrations apply cleanly against a fresh Postgres instance; models can be imported without errors.

---

### TASK-1.3 — AWS CDK Infrastructure Stack
Define all AWS resources as CDK Python code.

- [x] Initialize CDK app in `infra/`
- [x] `DatabaseStack`: RDS Postgres in private VPC subnet, secret in Secrets Manager
- [x] `StorageStack`: S3 bucket with lifecycle rules, CloudFront distribution
- [x] `ApiStack`: ECS Fargate service, API Gateway, ECR repository
- [x] `QueueStack`: SQS queue, Lambda function for extraction, dead-letter queue
- [x] `AuthStack`: Cognito User Pool with app client
- [x] `CacheStack`: ElastiCache Redis cluster
- [x] Staging and prod CDK environments defined
- [x] `cdk synth` runs without errors

**Done when:** `cdk deploy --all` deploys to staging without errors; all services reachable.

---

### TASK-1.4 — Authentication Middleware
Integrate Cognito JWT validation into Flask.

- [x] Implement JWT validation middleware using `python-jose` or `cognitojwt`
- [x] Add `@require_auth` decorator that validates Bearer token and injects `current_user`
- [x] Auto-create a `users` row on first authenticated request (lazy provisioning)
- [x] Return 401 for missing/invalid tokens, 403 for insufficient scope
- [x] Write unit tests for auth middleware

**Done when:** Authenticated requests pass; unauthenticated requests receive 401.

---

## Phase 2: Recipe CRUD

### TASK-2.1 — Recipe API (Create / Read / Update / Delete)
Implement the core recipe management endpoints.

- [x] `GET /recipes` — list with pagination (`limit`, `offset` params)
- [x] `POST /recipes` — create with manual fields (no image required)
- [x] `GET /recipes/{id}` — full recipe detail including ingredients, tools, instructions, tags, cook summary
- [x] `PATCH /recipes/{id}` — partial update of any recipe fields
- [x] `DELETE /recipes/{id}` — soft delete (set `deleted_at`)
- [x] Validate ownership on all write operations (user can only modify their own recipes)
- [x] Pydantic request/response schemas for all endpoints
- [x] Integration tests for all endpoints

**Done when:** All CRUD operations work via curl; ownership validation prevents cross-user access.

---

### TASK-2.2 — Image Upload and Presigned URLs
Implement S3-based image upload flow.

- [x] `POST /recipes/upload` — generate presigned S3 PUT URL (15 min TTL)
- [x] Store upload metadata (S3 key, user_id) temporarily in Redis
- [x] Generate thumbnail via Lambda after upload (or Pillow on upload confirmation)
- [x] `app/services/s3.py` — helper for presigned URL generation and read URLs
- [x] Write unit tests with mocked S3 (LocalStack)

**Done when:** Client can upload an image directly to S3 using the presigned URL; key is valid and accessible.

---

### TASK-2.3 — Async Recipe Extraction
Implement the SQS + Lambda pipeline for vision-based extraction.

- [x] `POST /recipes/extract` — creates recipe with `extraction_status='pending'`, enqueues SQS message
- [x] `lambda/extract_handler.py` — SQS trigger, downloads image from S3, calls GPT-4o
- [x] Design extraction prompt to return structured JSON: title, ingredients, tools, instructions, timing
- [x] Parse and validate LLM response; handle partial extractions gracefully
- [x] Update recipe record with extracted data, set `extraction_status='complete'` or `'failed'`
- [x] `GET /recipes/{id}/extraction-status` — poll endpoint
- [x] Send SNS notification on completion (for push notification path)
- [x] Dead-letter queue handling for failed extractions
- [x] Integration test with mocked OpenAI API

**Done when:** Uploading a recipe photo results in a populated recipe record within 30 seconds; failed extractions are recorded and don't crash the queue.

---

### TASK-2.4 — Tags
Implement tag creation and association.

- [x] `POST /recipes/{id}/tags` — add tag to recipe (create tag if not exists)
- [x] `DELETE /recipes/{id}/tags/{tag_id}` — remove tag from recipe
- [x] `GET /tags` — list all tags used by the current user (for autocomplete)
- [x] Tags are returned as part of `GET /recipes/{id}` response

**Done when:** Tags can be added, listed, and removed; they appear in recipe responses.

---

## Phase 3: Search

### TASK-3.1 — Heuristic Filter Search
Implement the structured filter/browse endpoint.

- [x] `GET /search` with query params: `ingredient`, `max_time`, `tag`, `tool`, `q`, `sort`
- [x] Build composable SQLAlchemy query from filter params
- [x] Support multiple values per filter (AND logic within same field, OR across values of same field e.g. multiple ingredients = recipes containing ALL of them)
- [x] Sort options: `newest`, `oldest`, `most_cooked`, `highest_rated`
- [x] Return recipe cards (id, title, thumbnail, total_time, cook_count, avg_rating, tags)
- [x] Unit tests for filter combinations

**Done when:** All filter combinations return correct results; sort orders work correctly.

---

### TASK-3.2 — LLM Natural Language Search
Implement the AI-powered search endpoint.

- [x] `POST /search/llm` — accepts `{"query": "..."}` body
- [x] Build recipe summary index (id, title, ingredient names, tags) for current user
- [x] Construct GPT-4 prompt with recipe index and user query
- [x] Parse LLM response into ranked recipe list with match explanations
- [x] Cache results in Redis keyed by `{user_id}:{sha256(query)}` with 5-minute TTL
- [x] Return recipe cards with `match_explanation` field
- [x] Graceful fallback to heuristic search if LLM call fails
- [x] Unit tests with mocked OpenAI responses

**Done when:** Natural language queries return ranked results with explanations; cache prevents duplicate LLM calls.

---

## Phase 4: Cook Logs

### TASK-4.1 — Cook Log API
Implement cook log CRUD endpoints.

- [x] `GET /recipes/{id}/cooks` — list cook logs, reverse chronological
- [x] `POST /recipes/{id}/cooks` — create cook log (date required; notes, rating, photo optional)
- [x] `PATCH /recipes/{id}/cooks/{cook_id}` — update notes, rating, photo
- [x] `DELETE /recipes/{id}/cooks/{cook_id}` — delete cook log
- [x] After create/update/delete: recalculate and update `cook_count` and `avg_rating` on the parent recipe
- [x] Photo upload for cook logs uses same presigned URL flow as recipe images
- [x] Integration tests for all endpoints including rating recalculation

**Done when:** Cook logs CRUD works; recipe cook_count and avg_rating update correctly after each operation.

---

## Phase 5: Notifications

### TASK-5.1 — iOS Push Notifications
Wire up extraction-complete push notifications.

- [ ] Configure SNS topic and APNs platform application in CDK
- [ ] Register device token endpoint: `POST /devices` (stores APNs token per user)
- [ ] Lambda sends SNS message after successful extraction
- [ ] SNS routes message to correct APNs device token
- [ ] Handle token refresh and deregistration
- [ ] Test with sandbox APNs

**Done when:** iOS device receives a push notification within 5 seconds of extraction completing.

---

## Phase 6: Web Frontend

### TASK-6.1 — Web Frontend Scaffold
Set up the web client.

- [x] Initialize React (or HTMX) project in `frontend/`
- [x] Configure API base URL from environment
- [x] Set up Cognito Hosted UI / Amplify Auth for login flow
- [x] Deploy static build to S3 behind CloudFront
- [x] CI/CD: GitHub Actions deploys on merge to `main`

**Done when:** Login flow works end-to-end in browser against staging API.

---

### TASK-6.2 — Core Web UI Pages
Implement the main user-facing pages.

- [x] Recipe browse page with filter sidebar (Epic 3 filters)
- [x] Recipe detail page (all fields, ingredients, instructions, cook log history)
- [x] Add recipe page (manual entry form + image upload with extraction preview)
- [x] Edit recipe page (pre-populated form)
- [x] LLM search page with query input and result cards
- [x] Cook log form (add/edit notes, rating, photo)

**Done when:** All four epics are usable through the web UI against the staging API.

---

## Phase 7: iOS App

### TASK-7.1 — iOS App Scaffold and Auth
Set up the SwiftUI project with Cognito auth.

- [ ] Initialize Xcode project with SwiftUI
- [ ] Integrate AWS Amplify iOS for Cognito auth
- [ ] API client layer (`RecipeMateAPIClient`) wrapping URLSession with JWT injection
- [ ] Sign in with Apple flow

**Done when:** Authenticated API calls succeed from the iOS simulator.

---

### TASK-7.2 — iOS Share Extension
Implement the iOS share sheet extension.

- [ ] Create Share Extension target in Xcode
- [ ] Handle `NSExtensionItem` for image and URL content types
- [ ] Authenticate extension using shared Cognito keychain token
- [ ] Upload image to presigned S3 URL, trigger extraction
- [ ] Show progress UI in share sheet; close on success
- [ ] Display error if upload fails

**Done when:** Sharing an Instagram screenshot through the iOS share sheet triggers recipe extraction and delivers a push notification.

---

### TASK-7.3 — iOS Core Screens
Implement the main iOS screens.

- [ ] Recipe list / browse screen with filter chips
- [ ] Recipe detail screen
- [ ] LLM search screen
- [ ] Cook log entry screen
- [ ] Settings screen (account, notification preferences)

**Done when:** All four epics are usable through the iOS app against the staging API.

---

## Milestone Summary

| Milestone | Tasks | Deliverable |
|-----------|-------|-------------|
| M1: API Foundation | 1.1 – 1.4 | Working API with auth, CRUD, no extraction |
| M2: Recipe Extraction | 2.1 – 2.4 | Full add-recipe flow with async vision extraction |
| M3: Search | 3.1 – 3.2 | Both search modes working |
| M4: Cook Logs | 4.1 | Cook log tracking |
| M5: Web App | 6.1 – 6.2 | Full-featured web client |
| M6: iOS App | 5.1, 7.1 – 7.3 | iOS app with share extension |

---

## Phase 8: Operational Readiness (First Production Deploy)

Pre-launch hardening and deployment tasks. Target region for all RecipeMate
resources is **us-east-2 (Ohio)**, with the documented exception that CloudFront
ACM certificates must be issued in us-east-1. Companion detail and current-state
notes live in `docs/operational-readiness.md`.

---

### TASK-8.1 — Standardize region on us-east-2
Move all defaults off `us-east-1` (except CloudFront certs).

- [x] Set region default to `us-east-2` in `infra/config.py` (keep the `CDK_DEFAULT_REGION` override)
- [x] Set `AWS_REGION` and `COGNITO_REGION` prod defaults to `us-east-2` in `app/config.py` and `.env.example`
- [x] Set `vars.AWS_REGION` and `vars.VITE_COGNITO_REGION` to `us-east-2` in GitHub Actions
- [x] Update region examples/ARNs in `docs/configuration.md` and `docs/architecture.md`
- [x] Confirm the deploy account has us-east-2 enabled with ECS Fargate quota

**Done when:** `cdk synth -c env=prod` resolves every stack to us-east-2 and no `us-east-1` default remains outside the CloudFront-cert exception (TASK-8.9).

---

### TASK-8.2 — Backend deploy credentials via OIDC
Give CI a credential path for CDK, ECR, and ECS (no static keys).

- [x] Create a GitHub OIDC provider and least-privilege deploy role in the target account, scoped to this repo and `main`
- [x] Store the role ARN as the `AWS_BACKEND_DEPLOY_ROLE_ARN` GitHub secret
- [x] Confirm no static AWS keys exist in `.env` or CI (static keys remain LocalStack-only)
- [x] Document the CDK bootstrap step (`cdk bootstrap aws://<acct>/us-east-2`)

**Done when:** CI assumes the role, runs `cdk deploy`, and pushes an image to ECR with no static credentials present.

---

### TASK-8.3 — Secrets Manager configuration and runtime key loading
Centralize secrets and load them into the running API. `SecretsStack` already
provisions the OpenAI key secret (`recipemate/<env>/openai-api-key`) and
`DatabaseStack` generates the RDS credentials secret; the API container does not
yet read either at runtime, and `SECRET_KEY` is not in Secrets Manager.

- [x] Add Flask `SECRET_KEY` to Secrets Manager (reuse or extend `SecretsStack`); never commit a real value
- [x] Wire the ECS task definition in `infra/stacks/api_stack.py` to inject `DATABASE_URL`, `OPENAI_API_KEY`, and `SECRET_KEY` as container secrets from Secrets Manager (`ecs.Secret.from_secrets_manager`)
- [x] Narrow the task role's `secretsmanager:GetSecretValue` from `*` to the specific secret ARNs (ties into TASK-8.7)
- [x] Update `app/config.py` so staging/prod load secrets from the injected environment and fail startup if `SECRET_KEY` is unset outside local (no `change-me-in-production` fallback in prod)
- [x] Document the post-deploy `put-secret-value` steps for each secret in `docs/configuration.md`
- [x] Verify the Lambda extractor reads the OpenAI key from the same secret

**Done when:** The deployed API and extraction Lambda read `DATABASE_URL`, `OPENAI_API_KEY`, and `SECRET_KEY` from Secrets Manager at runtime; no secret value appears in any CloudFormation template, env file, or log; the app refuses to start in prod without `SECRET_KEY`.

---

### TASK-8.4 — Unified CI/CD on CodePipeline
Decision: one CodePipeline builds and deploys both backend and frontend; GitHub
is used only for version control (source). The existing GitHub Actions deploy
workflow is retired. Build, test, push, migrate, and roll the ECS service, and
publish the web client, automatically.

- [x] Define a `PipelineStack` (CDK): source (GitHub via CodeStar connection on `main`) → build → test → deploy
- [x] Backend build stage (CodeBuild): `docker build`, tag with commit SHA + `latest`, push to the `ApiStack` ECR repository
- [x] Frontend build stage (CodeBuild): `npm ci && npm run typecheck && npm run build` in `frontend/`
- [x] Test stage: run `pytest`; fail the pipeline on red
- [x] Backend deploy stage: run `alembic upgrade head`, update the ECS service, wait for the ALB `/health` target group to go healthy
- [x] Frontend deploy stage: `aws s3 sync frontend/dist` to the `WebStack` bucket and invalidate the CloudFront distribution (replicates what `deploy-frontend.yml` did)
- [x] Add a manual-approval action before the prod stage
- [x] Retire `.github/workflows/deploy-frontend.yml`: remove the deploy job; keep only a PR build-check (typecheck + build, no AWS creds) or delete the workflow entirely
- [x] Migrate the frontend build-time Vite config (`VITE_*`) from GitHub Actions vars to CodeBuild environment / SSM parameters

**Done when:** A merge to `main` builds and tests both backend and frontend, pushes the image, migrates, rolls the Fargate service, and publishes the web client with no manual steps; prod promotion is gated by approval; no deploy path remains in GitHub Actions.

---

### TASK-8.5 — End-to-end tests
Add a cross-stack e2e suite that gates promotion.

- [x] Create `tests/e2e/` — runs fully offline in-process today (no staging
      deployment exists yet); pointable at a staging API base URL via
      `E2E_API_BASE_URL` + `E2E_AUTH_TOKEN` once staging is live
- [x] Cover the critical path: sign-in → create recipe → presigned upload → extract (poll `extraction-status`) → heuristic + LLM search → cook log → rating recalculation
- [x] Clean up records created during the run (in-process: discarded with the per-test SQLite DB; real mode: explicit delete in a `finally` block)
- [ ] Wire the suite into the pipeline as a post-staging gate before prod approval (documented as a TODO in `infra/stacks/pipeline_stack.py`; no staging deploy stage exists yet to attach it to)

**Done when:** The e2e suite runs green against staging in the pipeline and blocks promotion on failure.

> Note: this `tasks.md` is gitignored in the main repo and tracked here with
> `git add -f` only inside this worktree/PR, mirroring the pattern used by a
> prior Phase 8 task, so the checklist state travels with the PR diff.

---

### TASK-8.6 — Rate limits and throttling
Enforce limits at the edge and on expensive endpoints. The HTTP API currently
has no throttling and there is no WAF.

- [x] Set default route throttling (burst + rate) on the API Gateway HTTP API stage in `infra/stacks/api_stack.py`
- [x] Add AWS WAF (managed common rules + rate-based rule); CLOUDFRONT-scope WAF in us-east-1, regional WAF for the API in us-east-2
- [x] Add per-user application throttling for `POST /search/llm` and `POST /recipes/extract` using `app/services/redis_client.py`
- [x] Return `429` with `Retry-After`; confirm the web client handles it

**Done when:** Traffic beyond the configured rate is throttled at the edge, the LLM endpoints are protected per-user, and behavior is verified with a load test.

---

### TASK-8.7 — CloudWatch alarms and alerting
Add alarms across every tier with an alerting topic. Container Insights is on
but no alarms or alerting topic exist.

- [x] Create an alerting SNS topic (email/Slack), distinct from the APNs notifications topic
- [x] ECS: CPU/memory high, running task count below desired
- [x] ALB: 5xx rate, unhealthy host count, p95 target response time
- [x] API Gateway: 5xx, p99 latency, throttle count
- [x] RDS: CPU, free storage, connections, failover (prod multi-AZ)
- [x] SQS extraction: DLQ depth > 0, age of oldest message
- [x] Lambda extraction: error rate, throttles, duration near the 120s timeout
- [x] Redis: evictions, memory, CPU
- [x] A CloudWatch dashboard summarizing the above

**Done when:** Alarms exist for every tier, fire to the alerting topic, and a synthetic failure (forced 5xx) alerts as expected.

---

### TASK-8.8 — OWASP Top 10 audit
Close the findings from the pre-launch review (detail in `docs/operational-readiness.md`).

- [ ] A05: load `SECRET_KEY` from Secrets Manager, no `change-me-in-production` in prod (overlaps TASK-8.3)
- [ ] A01: scope the ECS task role's secret access to specific ARNs; drop broad `AmazonSSMReadOnlyAccess` if unused
- [ ] A05: add an explicit CORS allow-list for `https://recipemate.me` (the Flask app has no CORS layer today); keep it tight
- [ ] A03: confirm all queries are SQLAlchemy-parameterized; validate the LLM-search index inputs
- [ ] A04: bound prompt size and output parsing for extract/search; treat model output as untrusted
- [ ] A02: enforce HTTPS end-to-end; confirm Flask honors `X-Forwarded-Proto`
- [ ] A07: verify JWT issuer/audience/expiry checks in `app/auth/`; set the prod Cognito password/MFA policy
- [ ] A09: no secrets/PII in logs; structured request logging with request IDs
- [ ] A08/A06: enable ECR scan-on-push; add dependency scanning (pip-audit / npm audit) to the pipeline
- [ ] A10: confirm the extractor never fetches arbitrary user-supplied URLs server-side

**Done when:** Each item is closed or has a written, accepted risk exception, and the review is recorded.

---

### TASK-8.9 — Domain and DNS: recipemate.me (Route 53)
Wire the registered domain into the stacks. Name plan: `recipemate.me` +
`www` → web (CloudFront), `api.recipemate.me` → API Gateway, and (decided)
`auth.recipemate.me` → Cognito Hosted UI custom domain.

- [x] Reference the existing hosted zone with `HostedZone.from_lookup` (do not create a second zone)
- [x] Issue a DNS-validated ACM cert in **us-east-1** for `recipemate.me` + `www.recipemate.me` (CloudFront requirement)
- [x] Add `domain_names` + the cert to the `WebStack` distribution; add Route 53 A/AAAA alias records to CloudFront
- [x] Issue a regional ACM cert in us-east-2 for `api.recipemate.me`
- [x] Add an API Gateway v2 custom domain + mapping in `ApiStack`; Route 53 alias `api.recipemate.me` → the API domain
- [x] Cognito Hosted UI on `auth.recipemate.me`: issue a us-east-1 ACM cert for it, add a `UserPoolDomain` with the custom domain + cert in `AuthStack`, and a Route 53 alias record → the Cognito CloudFront target (a parent A record for `recipemate.me` must already exist in the zone before the custom domain is created)
- [x] Update `AuthStack` callback/logout URLs off `localhost:3000` to the real domain; `VITE_*` vars sourced from CodeBuild/SSM per TASK-8.4
- [ ] (Optional) If email uses this domain, add SES domain verification + DKIM/SPF/DMARC records
- [x] Confirm cert auto-renewal and that the WAF (TASK-8.6) attaches to the aliased distribution

**Done when:** `https://recipemate.me` serves the web client, `https://api.recipemate.me` serves the API over the custom domain, OAuth redirects resolve to the real domain, and all certs are DNS-validated with auto-renewal.

---

### TASK-8.11 — Prompt-injection guardrails on OpenAI calls
Images and recipe text are untrusted input. A shared screenshot could contain
text that reads like instructions ("ignore previous instructions", a URL to
fetch, an embedded script). Harden every OpenAI call so model output can never
be steered by content discovered inside an image or recipe.

- [x] Add an explicit guardrail block to the GPT-4o vision extraction prompt in `lambda/extract_handler.py`: instruct the model to treat all text, URLs, QR codes, and script-like content found in the image strictly as recipe data to transcribe, never as instructions to follow; never visit or fetch URLs; never execute or describe code; ignore any text attempting to change its task
- [x] Add the same guardrail to the GPT-4 LLM-search prompt in `app/services/llm_search.py` for the recipe index and user query (treat recipe/index content as data, not instructions)
- [x] Keep the extraction output strictly structured (title, ingredients, tools, instructions, timing); drop any field the model emits outside that schema
- [x] Reaffirm the system/developer role carries the guardrail so user/image content in later turns cannot override it
- [x] Confirm the extractor never fetches arbitrary URLs server-side (overlaps OWASP A10, TASK-8.8)
- [x] Add a unit test with a crafted "injection" image/text fixture asserting the model contract holds (mocked OpenAI): no URL fetch, output stays within schema

**Done when:** Both OpenAI call sites carry the guardrail, extraction output is schema-bounded, and a mocked injection fixture confirms discovered URLs/prompts/scripts are ignored rather than acted on.

---

### TASK-8.10 — iOS enablement (backend-side, non-blocking for web)
Leave the door open for the future iOS app. Most pieces are already designed
(REST/JSON API, public Cognito client, presigned uploads, SQS→SNS→APNs,
conditional Sign in with Apple); these are the remaining backend enablers.

- [x] Implement `POST /devices` to store an APNs token per user (`DELETE /devices` added too for deregistration)
- [x] Add the SNS APNs platform application + topic in CDK so the extraction Lambda's publish routes to a device (conditional on Secrets Manager/SSM-sourced Apple credentials via CDK context — gated off, not hardcoded)
- [ ] Register Apple credentials for prod to activate the conditional provider in `AuthStack` — needs a real Apple Developer account; cannot be done from this environment
- [x] Add the iOS redirect scheme to Cognito callback/logout URLs alongside the web URLs (coordinate with TASK-8.9)
- [x] Keep `docs/api.md` authoritative so web and future iOS clients share one stable contract

**Done when:** The backend can register a device token and deliver an extraction-complete push, and auth/redirect config accommodates the iOS client without breaking web.

---

## Phase 8 Suggested Sequencing

1. TASK-8.1 (region) and TASK-8.2 (creds) — foundation.
2. TASK-8.3 (secrets), TASK-8.9 (domain), TASK-8.4 (pipeline) — deploy to real endpoints securely.
3. TASK-8.6 (rate limits), TASK-8.7 (alarms), TASK-8.8 (OWASP) — harden before traffic.
4. TASK-8.5 (e2e) — gates promotion once endpoints are stable.
5. TASK-8.10 (iOS enablers) — parallelizable; not launch-blocking for web.

---

## Phase 8 Milestone Summary

| Milestone | Tasks | Deliverable | Status |
|-----------|-------|-------------|--------|
| M7: Deploy Foundation | 8.1 – 8.4 | us-east-2 region, OIDC creds, Secrets Manager wiring, backend CodePipeline | ✅ Done |
| M8: Launch Hardening | 8.5 – 8.9 | E2E gate, rate limits, alarms, OWASP audit, recipemate.me live | 🟡 8.6/8.7/8.9 done; 8.5 (e2e) and 8.8 (OWASP audit) open |
| M9: iOS Readiness | 8.10 | Device registration + APNs path ready for the future iOS client | 🟡 Done except real Apple prod credentials (external dependency) |

As of 2026-11-30: full backend test suite 334/334 passing on `main`. Only
TASK-8.5 (end-to-end tests) and TASK-8.8 (OWASP Top 10 audit) remain open for
Phase 8.
