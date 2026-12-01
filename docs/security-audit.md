# OWASP Top 10 Security Audit — TASK-8.8

Date: 2026-11-30. Reviewed against the code actually merged to `main` (through
TASK-8.11), not against the task checklist's prior assumptions. Companion
summary lives in `docs/operational-readiness.md` (OR-7); this document is the
authoritative per-item record with evidence.

Legend: **closed-by-code** (fixed in this task) · **closed-by-prior-task**
(already correct, verified not assumed) · **accepted-risk-exception** (cannot
be closed without a live AWS account/deploy).

---

## A05:2021 — Security Misconfiguration: `SECRET_KEY`

**Status:** closed-by-prior-task (TASK-8.3; re-verified here, no code change).

`app/config.py` defines `_INSECURE_SECRET_KEY_DEFAULT = "change-me-in-production"`.
`_SecretKeyEnforcedConfig._require_real_secret_key` (used by `StagingConfig`
and `ProdConfig`) raises `RuntimeError` at `get_config()` time if `SECRET_KEY`
is unset or still equal to that placeholder. `LocalConfig` is exempt, so local
dev/tests are unaffected.

**Evidence:**
- `app/config.py:_SecretKeyEnforcedConfig._require_real_secret_key`
- `app/config.py:get_config` (calls the check for any `_SecretKeyEnforcedConfig` subclass)
- `tests/test_config.py::test_deployed_rejects_default_secret_key`
- `tests/test_config.py::test_deployed_accepts_real_secret_key`
- `tests/test_config.py::test_local_allows_insecure_default`

---

## A01:2021 — Broken Access Control: ECS task role secret scope

**Status:** closed-by-prior-task (TASK-8.3; re-verified here, no code change).

The ECS task role's `secretsmanager:GetSecretValue` grant is scoped to the
three specific secret ARNs the container needs (DB, OpenAI, Flask
`SECRET_KEY`) via `secret.grant_read(task_role)` plus one explicit
`iam.PolicyStatement` for any secret passed without a ready-made `ISecret`.
No `Resource: "*"` grant exists, and `AmazonSSMReadOnlyAccess` is not attached
to the role (confirmed by grep — the only managed policy attached is
`service-role/AmazonECSTaskExecutionRolePolicy` on the *execution* role, which
is a distinct role used only for ECR pulls and log writes, not secret reads).

**Evidence:** `infra/stacks/api_stack.py:206-241`.

---

## A05:2021 — Security Misconfiguration: CORS allow-list

**Status:** closed-by-code (this task).

**Before:** the Flask app registered no CORS layer at all — no `flask_cors`,
no manual `Access-Control-*` header handling. Any origin calling the API from
a browser would be blocked by the *browser's* same-origin policy, but the API
itself asserted no explicit policy, which is fragile (a future proxy/CDN
change could silently open it up) and gave no defense-in-depth.

**Fix:** added `Flask-Cors` (`requirements.txt`), wired via
`flask_cors.CORS(app, origins=app.config["CORS_ALLOWED_ORIGINS"],
supports_credentials=False)` in `app/__init__.py:create_app`.
`CORS_ALLOWED_ORIGINS` (`app/config.py`) is an explicit allow-list — no
wildcard — defaulting to `https://recipemate.me`, `https://www.recipemate.me`,
`https://api.recipemate.me`, plus `localhost`/`127.0.0.1` on ports 3000/5173
for local dev (Docker Compose / Vite). Overridable per-environment via the
`CORS_ALLOWED_ORIGINS` env var (comma-separated) without a code change.
`supports_credentials=False` because auth is a bearer token in the
`Authorization` header, not a cookie — there is nothing for the browser to
treat as a credentialed CORS request.

**Evidence:**
- `app/config.py:Config.CORS_ALLOWED_ORIGINS`
- `app/__init__.py` (`CORS(...)` call in `create_app`)
- `requirements.txt` (`Flask-Cors==4.0.1`)
- `tests/test_security_middleware.py::test_allowed_origin_gets_cors_header`
- `tests/test_security_middleware.py::test_disallowed_origin_gets_no_cors_header`
- `tests/test_security_middleware.py::test_localhost_dev_origin_is_allowed`

---

## A03:2021 — Injection: SQL parameterization

**Status:** closed-by-prior-task (re-verified here, no code change needed).

Grepped `app/` and `lambda/` for raw SQL string formatting (f-strings/`%`/`.format()`
building a query), `.execute()` calls with concatenated SQL, and `text()` calls
with interpolated (non-bound) values:

- Every ORM-layer query (`app/routes/*.py`, `app/services/llm_search.py`,
  `app/services/redis_client.py`) goes through SQLAlchemy's query builder
  (`Recipe.query.filter(...)`, `func.lower(...)`, `.exists()`, etc.) — no raw
  SQL strings anywhere in that layer.
- `lambda/extract_handler.py` is the one module using `sqlalchemy.text()`
  directly (it runs outside Flask/the ORM by design — see its own docstring).
  Every one of its `text(...)` calls uses named bound parameters
  (`:recipe_id`, `:status`, `:name`, etc.) passed through the `params=` dict
  of `conn.execute(...)`; none interpolates a Python value into the SQL string
  itself. This is true even for the dynamic `f"DELETE FROM {table} ..."` in
  `_persist_extraction`'s idempotency step — `table` is one of the three
  hardcoded literal strings `("ingredients", "tools", "instructions")`, never
  attacker-controlled input, so the f-string there is safe table-name
  selection, not injectable SQL.
- The LLM-search index (`app/services/llm_search.py:_index_from_recipes`)
  reads already-ORM-loaded column values (`recipe.title`, `ing.name`,
  `tag.name`) into a plain dict for the prompt. It is never used to build a
  query — it is JSON-serialized into the LLM's user turn — so there is no SQL
  injection surface from recipe content, only the (already-closed, see
  TASK-8.11) prompt-injection surface.

**Evidence:** `app/routes/search.py:_apply_filters` (every filter via
`query.filter(...)` / `.exists()`); `lambda/extract_handler.py:_set_status`,
`_recipe_exists`, `_persist_extraction` (all bound `:param` placeholders).

---

## A04:2021 — Insecure Design: bound LLM inputs

**Status:** closed-by-code (this task) + closed-by-prior-task.

**Already bounded (prior task, re-verified):** `POST /search/llm`'s query is
capped at `MAX_QUERY_LENGTH = 1000` characters
(`app/schemas/search.py:LlmSearchRequest._query_valid`), rejected as a 400
over that length. Output parsing (`_parse_rankings` in
`app/services/llm_search.py`) only ever extracts `recipe_id` /
`match_explanation` per entry, dropping anything else the model emits
(TASK-8.11).

**Gap closed (this task):** the extraction Lambda had no size bound on the
image it downloads from S3 before base64-encoding it into the GPT-4o vision
payload — an unbounded upload could become an unbounded (and costly) LLM
request. Added `MAX_EXTRACTION_IMAGE_BYTES = 10 * 1024 * 1024` (10 MiB, a
generous bound for a phone photo or screenshot) in `lambda/extract_handler.py`,
enforced in `_download_image` two ways: against the S3 object's reported
`ContentLength` (fails fast without reading the body) and against the actual
downloaded body length (so a missing or understated `ContentLength` header
cannot bypass the check). An oversized image raises `BadInputError`, which
`_process_record` already treats as non-retryable bad input — the recipe is
marked `'failed'` and the message is not redelivered, since a bigger image
will not shrink on a retry.

Output parsing for extraction (`_parse_extraction`) was already schema-bounded
to the nine documented keys (TASK-8.11, re-confirmed, no change needed).

**Evidence:**
- `app/schemas/search.py:MAX_QUERY_LENGTH`, `LlmSearchRequest._query_valid`
- `lambda/extract_handler.py:MAX_EXTRACTION_IMAGE_BYTES`, `_download_image`
- `tests/lambda/test_extract_handler.py::test_download_image_accepts_object_within_limit`
- `tests/lambda/test_extract_handler.py::test_download_image_rejects_oversized_content_length`
- `tests/lambda/test_extract_handler.py::test_download_image_rejects_oversized_body_when_length_header_absent`
- `tests/lambda/test_extract_handler.py::test_oversized_image_marks_recipe_failed_without_retry`

---

## A02:2021 — Cryptographic Failures: HTTPS end-to-end

**Status:** closed-by-code (this task) + accepted-risk-exception (edge
confirmation needs a live deploy).

**Edge (prior task, OR-9/TASK-8.9, not re-done):** CloudFront redirects HTTP
to HTTPS and enforces `TLS1.2_2021`; the API Gateway custom domain is
HTTPS-only by construction.

**Gap closed (this task):** Flask itself had no `ProxyFix`, so
`request.is_secure` (and anything `url_for`-generated) would see the private
HTTP hop between the ALB and the container rather than the client-facing
HTTPS scheme the ALB forwards via `X-Forwarded-Proto`. Added
`werkzeug.middleware.proxy_fix.ProxyFix(app.wsgi_app, x_for=1, x_proto=1,
x_host=1, x_port=1)` in `app/__init__.py:create_app`, trusting exactly one
upstream proxy hop (the ALB) — deliberately conservative so a client cannot
spoof `X-Forwarded-Proto` directly against the container (CloudFront/ALB sits
in front and sets it itself).

**Accepted-risk exception:** confirming the header value and TLS chain survive
correctly across the real CloudFront → ALB → ECS hop sequence needs a live
deploy; this cannot be exercised from a credential-free workspace. The code
change is unit-tested against the documented single-hop contract.

**Evidence:**
- `app/__init__.py` (`ProxyFix(...)` in `create_app`)
- `tests/test_security_middleware.py::test_proxy_fix_honors_forwarded_proto`

---

## A07:2021 — Identification and Authentication Failures

**Status:** closed-by-prior-task (JWT checks) + closed-by-code (this task, MFA).

**JWT validation (re-verified, no change needed):**
`app/auth/jwt.py:validate_token` verifies, in order: the token's `kid` header
against the live-fetched (and cached) JWKS, the RS256 signature, expiry
(`python-jose` raises `ExpiredSignatureError`), the issuer (built from the
configured region + user pool id, not accepted from the token), and the
client id — via the `audience` check for ID tokens (which carry `aud`) and an
explicit `claims["client_id"] == client_id` comparison for access tokens
(which omit `aud` entirely; Cognito's own documented behavior). Any failure
raises `AuthError` with the correct 401/403 status, rendered by the
`@app.errorhandler(AuthError)` handler in `app/__init__.py`.

**MFA policy (gap closed, this task):** `AuthStack`'s `cognito.UserPool` had
`password_policy` set but no `mfa` argument at all — Cognito's own default for
an omitted `mfa` is `OFF`, meaning there was no MFA option at all, let alone a
required one for production. Added `mfa=cognito.Mfa.REQUIRED` with
`mfa_second_factor=cognito.MfaSecondFactor(sms=False, otp=True)` for prod
(`env_name="prod"`, threaded through from `infra/app.py`'s
`config.name`), and `mfa=cognito.Mfa.OPTIONAL` (same TOTP-only second factor)
for staging — optional there so test accounts and CI sign-in flows are not
forced to enroll an authenticator device. SMS was deliberately left off (SS7
interception risk class, plus per-message cost); TOTP (an authenticator app)
needs neither.

**Evidence:**
- `app/auth/jwt.py:validate_token`
- `tests/auth/test_jwt.py` (signature/issuer/audience/expiry cases — pre-existing)
- `infra/stacks/auth_stack.py:AuthStack.__init__` (`mfa=`, `mfa_second_factor=`)
- `infra/app.py` (`AuthStack(..., env_name=config.name)`)

---

## A09:2021 — Security Logging and Monitoring Failures

**Status:** closed-by-code (this task).

**No-secrets-in-logs (re-verified, no change needed):** grepped every
`logger.*`/`logging.*` call in `app/` and `lambda/`; all reference ids,
counts, and status strings (e.g. "Extraction complete for recipe %s",
"LLM search failed for user %s ... falling back to heuristic") — never a
token, password, API key, or raw request/response body.

**Gap closed:** there was no structured per-request correlation id, so
tracing one request's log lines across a busy production log stream meant
guessing by timestamp proximity. Added, in `app/__init__.py`:
- A `before_request` hook that assigns `g.request_id = uuid.uuid4().hex` (a
  random id — carries no PII, no session/user data) and logs a
  `request start method=... path=...` line.
- An `after_request` hook that logs `request complete method=... path=...
  status=...` and sets the `X-Request-Id` response header to the same id, so
  a client-reported issue can be correlated back to server logs.
- A `logging.Filter` (`_RequestIdLogFilter`) registered on the root logger
  that injects the active request's id (or `"-"` outside a request context)
  into every log record via a new `%(request_id)s` field in the global
  `logging.basicConfig` format string — so every log line emitted during a
  request (not just the two hooks' own lines) carries the same id.

Alarms from OR-6 (CloudWatch) already cover infrastructure-level failure
signals (5xx rate, Lambda errors, DLQ depth); this closes the
application-level correlation gap OR-6 did not address.

**Evidence:**
- `app/__init__.py` (`_RequestIdLogFilter`, `_assign_request_id`, `_log_request_completion`)
- `tests/test_security_middleware.py::test_response_carries_request_id_header`

---

## A08:2021 / A06:2021 — Software and Data Integrity Failures / Vulnerable and Outdated Components

**Status:** closed-by-code (this task).

**ECR scan-on-push (gap closed):** `ecr.Repository` in
`infra/stacks/api_stack.py` had lifecycle rules but no `image_scan_on_push`.
Added `image_scan_on_push=True`, so every image pushed by the pipeline's
backend build stage is scanned (Amazon ECR basic scanning, CVE database) for
known OS-package vulnerabilities before the deploy stage can roll it to
Fargate.

**Dependency scanning (gap closed):** neither the backend test stage nor the
frontend build stage ran any dependency vulnerability scan.
- Backend: added `pip install pip-audit` to the Test CodeBuild project's
  install phase and `pip-audit -r requirements.txt -r requirements-dev.txt`
  as the first command in its build phase (`infra/stacks/pipeline_stack.py`),
  ahead of `pytest` — a found vulnerability now fails the Test stage (and
  therefore the pipeline) exactly like a red test would.
- Frontend: added `npm audit --audit-level=high --omit=dev` to the
  CodeBuild frontend build stage (`infra/stacks/pipeline_stack.py`), gating
  on high/critical findings in production dependencies only (`--omit=dev`
  excludes devDependencies-only CVEs that never ship in the built bundle, to
  avoid blocking a merge on a vulnerability with no runtime exposure). Added
  the identical check as a step in the GitHub Actions PR build-check
  (`.github/workflows/deploy-frontend.yml`), so a vulnerable dependency is
  caught at PR time too, before it ever reaches the CodePipeline source stage.

Dependencies were already pinned with exact versions in `requirements.txt` /
`requirements-dev.txt` / `frontend/package-lock.json` (prior state,
unaffected).

**Evidence:**
- `infra/stacks/api_stack.py` (`image_scan_on_push=True`)
- `infra/stacks/pipeline_stack.py` (Test project build spec: `pip-audit`
  install + build command; frontend build project build spec: `npm audit`
  build command)
- `.github/workflows/deploy-frontend.yml` ("Dependency audit (OWASP A08/A06)" step)

**Accepted-risk note:** pip-audit/npm-audit and ECR scanning only run their
first real scan on the next pipeline execution against a deployed pipeline —
nothing in this credential-free workspace can trigger that run or observe a
finding. The gating logic itself (fail the stage on a non-zero exit /
high-or-above finding) is the closed item; a specific CVE finding, if any
exists in the currently pinned versions, is an operator follow-up once the
pipeline runs for real.

---

## A10:2021 — Server-Side Request Forgery (SSRF)

**Status:** closed-by-prior-task (re-verified here, no code change needed;
overlaps TASK-8.11).

Re-ran the URL-fetch audit documented in
`.agents/tasks/verification-task-8-11.md`: grepped `app/` and `lambda/` for
`requests.get`/`requests.post`, `urlopen`, `httpx`, `aiohttp`, and
`http.client` call sites. Confirmed the same result still holds against
current `main`:

- The **only** server-side HTTP fetch anywhere in the codebase is
  `app/auth/jwt.py:get_jwks` → `requests.get(url, ...)`, where `url` is
  `_jwks_url()`, built entirely from server-side configuration (`COGNITO_REGION`
  + `COGNITO_USER_POOL_ID`) — never from a user-supplied value, recipe
  content, or model output. This is Cognito's own well-known JWKS endpoint,
  unrelated to recipe extraction/search, and poses no SSRF surface.
- Neither `lambda/extract_handler.py` nor `app/services/llm_search.py` (nor
  any other module) makes an outbound HTTP request fed by image content,
  user query text, or LLM output. TASK-8.11's guardrail tests actively prove
  this holds even under an injection attempt: both
  `tests/lambda/test_extract_handler.py::test_injection_attempt_in_model_response_is_not_acted_on`
  and
  `tests/search/test_llm_search.py::test_injection_via_query_and_recipe_content_is_not_acted_on`
  monkeypatch a `requests`-like stub onto the respective module that raises if
  `.get(...)` is ever called, then feed in a crafted payload containing a URL
  the model is told to "fetch" — and assert no exception fires, meaning no
  fetch attempt occurred.

**Evidence:**
- `app/auth/jwt.py:_jwks_url`, `get_jwks`
- `.agents/tasks/verification-task-8-11.md` (original audit)
- `tests/lambda/test_extract_handler.py::test_injection_attempt_in_model_response_is_not_acted_on`
- `tests/search/test_llm_search.py::test_injection_via_query_and_recipe_content_is_not_acted_on`

---

## Summary

| Item | Status |
|---|---|
| A05 — SECRET_KEY | closed-by-prior-task |
| A01 — IAM secret scope | closed-by-prior-task |
| A05 — CORS allow-list | closed-by-code |
| A03 — SQL parameterization | closed-by-prior-task |
| A04 — LLM input bounding | closed-by-code + closed-by-prior-task |
| A02 — HTTPS / X-Forwarded-Proto | closed-by-code (edge confirmation: accepted-risk-exception) |
| A07 — JWT validation / MFA | closed-by-prior-task (JWT) + closed-by-code (MFA) |
| A09 — Logging / request-id | closed-by-code |
| A08/A06 — ECR scan + dependency scanning | closed-by-code (scan execution: accepted-risk-exception) |
| A10 — SSRF | closed-by-prior-task |

Test suite: 334 pre-existing + 9 new = **343 passed, 0 failed**. `cdk synth`
sanity: `AuthStack` and `PipelineStack` (the two touched stacks with no
account-credential-dependent lookups) synthesize cleanly standalone;
`ApiStack`'s change (`image_scan_on_push=True`) is a 3-line addition unrelated
to its pre-existing VPC-lookup credential requirement, confirmed by isolated
diff review.
