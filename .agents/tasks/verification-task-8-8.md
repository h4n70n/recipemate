# Verification note — TASK-8.8 OWASP Top 10 audit

Branch: `feat/task-8-8-owasp` (worktree `task-8-8-owasp`, cut from `main` at
`46360ef`, which includes all merged Phase 8 work through TASK-8.11).

## Approach

Went through each of the 10 checklist items in
`.kiro/specs/recipemate/tasks.md` TASK-8.8 against the **current merged
code**, not the prior checkbox state. For each item: read the relevant source
(not assumed), confirmed already-closed items with evidence (no code change),
and implemented the genuinely missing pieces. Full per-item evidence and
closure rationale: `docs/security-audit.md`. Companion summary (extends the
existing OR-7 section): `docs/operational-readiness.md`.

## Findings before this task

Already closed by prior tasks (verified, not re-done):
- A05 `SECRET_KEY` fail-closed (TASK-8.3)
- A01 ECS task role secret ARN scoping, no `AmazonSSMReadOnlyAccess` (TASK-8.3)
- A03 SQL parameterization (all ORM + bound `text()` params)
- A04 `/search/llm` query length bound (pre-existing `MAX_QUERY_LENGTH`)
- A07 JWT issuer/audience/expiry validation (`app/auth/jwt.py`)
- A10 no server-side fetch of model/user-supplied URLs (TASK-8.11)

Genuine gaps found and closed in this task:
- A05 — no CORS layer at all on the Flask app
- A04 — no size bound on the image downloaded for extraction before it is
  base64-encoded into the GPT-4o vision payload
- A02 — no `ProxyFix`; Flask could not see the real client-facing scheme
  behind the ALB/CloudFront
- A07 — Cognito `UserPool` had no `mfa` setting (Cognito default: `OFF`)
- A09 — no per-request correlation id in logs
- A08/A06 — ECR repo had no `image_scan_on_push`; pipeline had no dependency
  vulnerability scanning (backend or frontend)

## Changes

- `requirements.txt` — added `Flask-Cors==4.0.1`.
- `app/config.py` — added `Config.CORS_ALLOWED_ORIGINS` (explicit allow-list,
  env-overridable, defaults to the prod/www/api domains + localhost dev ports).
- `app/__init__.py`:
  - Wired `flask_cors.CORS(app, origins=..., supports_credentials=False)`.
  - Wrapped `app.wsgi_app` in `werkzeug.middleware.proxy_fix.ProxyFix(x_for=1,
    x_proto=1, x_host=1, x_port=1)`.
  - Added `before_request`/`after_request` hooks assigning and logging a
    per-request `request_id` (uuid4), echoed as the `X-Request-Id` response
    header, plus a `logging.Filter` injecting it into every log record.
- `lambda/extract_handler.py` — added `MAX_EXTRACTION_IMAGE_BYTES` (10 MiB);
  `_download_image` now checks both the S3 `ContentLength` header and the
  actual downloaded body length, raising `BadInputError` (non-retryable) over
  the cap.
- `infra/stacks/api_stack.py` — `ecr.Repository(..., image_scan_on_push=True)`.
- `infra/stacks/auth_stack.py` — `AuthStack.__init__` now accepts `env_name`;
  `cognito.UserPool(mfa=Mfa.REQUIRED if prod else Mfa.OPTIONAL,
  mfa_second_factor=MfaSecondFactor(sms=False, otp=True))`.
- `infra/app.py` — `AuthStack(..., env_name=config.name)`.
- `infra/stacks/pipeline_stack.py` — backend Test CodeBuild project installs
  and runs `pip-audit` before `pytest`; frontend build CodeBuild project runs
  `npm audit --audit-level=high --omit=dev` before `npm run build`.
- `.github/workflows/deploy-frontend.yml` — added the same `npm audit` step to
  the PR build-check.
- `docs/operational-readiness.md` — OR-7 section rewritten with per-item
  closure status and evidence pointers (previously all 10 items were
  unchecked placeholders).
- `docs/security-audit.md` — new, full per-item audit record (closure status,
  before/after, evidence, accepted-risk exceptions).
- `.kiro/specs/recipemate/tasks.md` — created inside this worktree only
  (gitignored elsewhere, not present in `/home/dr1ftp1n/recipemate`'s copy;
  `git add -f`'d here per task instructions) with TASK-8.8 checked off.

### Tests added

- `tests/test_security_middleware.py` (new file):
  - `test_allowed_origin_gets_cors_header`
  - `test_disallowed_origin_gets_no_cors_header`
  - `test_localhost_dev_origin_is_allowed`
  - `test_proxy_fix_honors_forwarded_proto`
  - `test_response_carries_request_id_header`
- `tests/lambda/test_extract_handler.py` (appended):
  - `test_download_image_accepts_object_within_limit`
  - `test_download_image_rejects_oversized_content_length`
  - `test_download_image_rejects_oversized_body_when_length_header_absent`
  - `test_oversized_image_marks_recipe_failed_without_retry`

## Accepted-risk exceptions (cannot be fully closed without a live AWS account)

1. **A02 edge confirmation.** `ProxyFix` is unit-tested against its documented
   single-hop contract, but confirming `X-Forwarded-Proto` and the TLS chain
   survive correctly across the real CloudFront → ALB → ECS path needs a live
   deploy.
2. **A08/A06 scan execution.** ECR scan-on-push and the pip-audit/npm-audit
   pipeline gates are code/CDK changes validated by `cdk synth` and the test
   suite; the first real scan/audit run (and any CVE it might surface in
   currently pinned versions) only happens once the pipeline executes against
   a deployed account.

Both are documented with full rationale in `docs/security-audit.md` under
"Accepted-risk exceptions" / per-item "Accepted-risk note".

## Test run

```
pip install --target /home/dr1ftp1n/.kiro/crew/scratch/task-8-8-deps \
  -r requirements.txt -r requirements-dev.txt
```

Hit the documented pyOpenSSL/`GEN_EMAIL` conflict on `botocore`/`urllib3`
import; applied the known workaround:

```
pip install --target /home/dr1ftp1n/.kiro/crew/scratch/task-8-8-deps \
  --upgrade pyopenssl cryptography
```

Full suite, from the worktree root:

```
PYTHONPATH=/home/dr1ftp1n/.kiro/crew/scratch/task-8-8-deps python3 -m pytest -q
```

**Result: 343 passed** (334 pre-existing + 9 new), 0 failures, 0 errors.

## `cdk synth` sanity

No `cdk` CLI on PATH; used `npx -y aws-cdk@2.144.0` with Node 24
(`~/tools/node24/bin`) and `JSII_RUNTIME_PACKAGE_CACHE=disabled` to work around
a sandbox-ownership issue with the jsii package cache (unrelated to this task).

- `RecipeMate-Staging-Auth` and `RecipeMate-Staging-Pipeline` (the two touched
  stacks with no account-credential-dependent context lookups) **synthesize
  cleanly** standalone, with no errors.
- A full-app synth (`--all`) fails on `RecipeMate-Staging-Database`,
  `-Cache`, `-Api`, `-Web` with "Need to perform AWS calls ... but no
  credentials have been configured" — this is the documented **pre-existing**
  baseline (VPC AZ / `HostedZone.from_lookup` calls that need a real account;
  see OR-3/OR-5/OR-6's own synth notes in `docs/operational-readiness.md`),
  not something this task introduced. Confirmed `ApiStack`'s only change is
  the 3-line `image_scan_on_push=True` addition (via `git diff --stat`),
  unrelated to its pre-existing VPC-lookup requirement.

## Spec update

`.kiro/specs/recipemate/tasks.md` inside this worktree only (gitignored
elsewhere) — TASK-8.8 checked off with a closure note pointing at
`docs/security-audit.md`. The main repo's copy at
`/home/dr1ftp1n/recipemate/.kiro/specs/recipemate/tasks.md` was not touched.
