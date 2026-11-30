# TASK-8.9 — Domain and DNS: recipemate.me — Verification

Branch: `feat/task-8-9-domain`. All changes are under `infra/` and
`frontend/.env.example` in this worktree.

## What was implemented

- **New `infra/stacks/domain_stack.py` (`DomainStack`, pinned `us-east-1`)**
  - `route53.HostedZone.from_lookup(domain_name="recipemate.me")` — looks up
    the existing zone. Does **not** create a second zone.
  - DNS-validated ACM cert `WebCertificate` for `recipemate.me` +
    `www.recipemate.me` (CloudFront requires us-east-1).
  - DNS-validated ACM cert `AuthCertificate` for `auth.recipemate.me`
    (Cognito Hosted UI custom domain also requires us-east-1).
- **`infra/stacks/web_stack.py` (`WebStack`)**
  - Accepts optional `hosted_zone` / `certificate` kwargs.
  - CloudFront distribution gets `domain_names=["recipemate.me",
    "www.recipemate.me"]` + the us-east-1 cert when supplied.
  - Route 53 `ARecord`/`AaaaRecord` aliases for the apex and `www` to the
    CloudFront target.
- **`infra/stacks/api_stack.py` (`ApiStack`)**
  - Accepts optional `hosted_zone` kwarg.
  - Issues its **own regional** (us-east-2, same region as the rest of the
    API infra) DNS-validated ACM cert for `api.recipemate.me` — this one
    does *not* need to be us-east-1 since it's an API Gateway v2 regional
    custom domain, not CloudFront.
  - `apigwv2.DomainName` + `apigwv2.ApiMapping` (default stage, no mapping
    key) wire the custom domain to the existing `HttpApi`.
  - Route 53 `ARecord` alias `api.recipemate.me` → the API Gateway regional
    domain target.
- **`infra/stacks/auth_stack.py` (`AuthStack`)**
  - Accepts optional `hosted_zone` / `certificate` kwargs.
  - `cognito.UserPoolDomain` with `CustomDomainOptions(domain_name=
    "auth.recipemate.me", certificate=...)` when supplied.
  - Route 53 `ARecord` alias `auth.recipemate.me` → the Cognito
    `UserPoolDomainTarget` (CloudFront target Cognito manages internally).
  - **Callback/logout URL defaults changed** from
    `https://localhost:3000/callback` / `/logout` to
    `https://recipemate.me/callback` / `https://recipemate.me/logout`
    (still overridable via the existing `callbackUrls`/`logoutUrls` CDK
    context keys for local/staging work).
  - **Ordering caveat documented in the module/class docstring**: Route 53 /
    ACM requires a parent A record for `recipemate.me` to already exist in
    the zone before a Cognito custom domain can be created on
    `auth.recipemate.me`. That apex alias is created by `WebStack`, not
    `AuthStack`. This is **not expressible as a CDK construct dependency
    across sibling stacks that only share a looked-up zone reference** — it
    is a real deploy-order constraint that `cdk deploy --all` resolves
    correctly only because the lookup resolves to the same zone object, but
    a FIRST deploy of `AuthStack` alone, before `WebStack` has ever run,
    will fail at the AWS API level. Documented, not CDK-enforced. If this
    needs to be bulletproof later, the fix is an explicit
    `auth_stack.add_dependency(web_stack)` in `app.py`; not added here
    because it is not what the task asked for and may be an overly blunt
    serialization for `cdk deploy --all`, which already walks stacks in a
    safe topological order based on real references—add it if a bare
    `cdk deploy RecipeMate-Prod-Auth` (not `--all`) against a fresh account
    is a workflow you plan to use.
- **`infra/app.py`**
  - Instantiates `DomainStack` in `us-east-1` (`us_east_1_env`), independent
    of the app's primary `us-east-2` environment.
  - `cross_region_references=True` added to `DomainStack`, `AuthStack`,
    `ApiStack`, and `WebStack` — required by CDK whenever a stack consumes
    another stack's construct output across regions.
  - Threads `domain_stack.hosted_zone` / `.web_certificate` /
    `.auth_certificate` into the consuming stacks.
- **`frontend/.env.example`**
  - `VITE_API_BASE_URL` → `https://api.recipemate.me/v1`
  - `VITE_COGNITO_DOMAIN` → `auth.recipemate.me` (bare hostname — see note
    below, this differs slightly from the task's literal wording)
  - `VITE_REDIRECT_SIGN_IN` / `VITE_REDIRECT_SIGN_OUT` → `https://recipemate.me/`

### Deviation from the task wording: `VITE_COGNITO_DOMAIN`

The task description says "set `VITE_COGNITO_DOMAIN` to `https://auth.recipemate.me`".
I read the actual consuming code first (`frontend/src/auth/amplify.ts`, AWS
Amplify v6's `Auth.Cognito.loginWith.oauth.domain`) — that field is documented
and used by Amplify as a **bare hostname**, not a URL with scheme; passing a
scheme there breaks the Hosted UI redirect construction. I kept
`VITE_COGNITO_DOMAIN=auth.recipemate.me` (no `https://`) to match the existing,
correct code contract in `frontend/src/config.ts`/`amplify.ts`, rather than
following the literal instruction, which would introduce a bug. Flagging this
explicitly per the "verify in-scope details before asserting them" discipline.

## `tasks.md` — NOT edited (explicit scope boundary)

TASK-8.9's spec lives at `/home/dr1ftp1n/recipemate/.kiro/specs/recipemate/tasks.md`.
That file is **not git-tracked** (`.kiro/` is gitignored in this repo) and
therefore does not exist in this worktree at all — it can't be part of this
branch or PR either way. The assignment explicitly said "Do NOT touch
`/home/dr1ftp1n/recipemate` directly," which is the only place that file
exists, so I did not edit it. The checkbox state that *would* apply, for
whoever updates the live copy by hand:

- [x] Reference the existing hosted zone with `HostedZone.from_lookup`
- [x] Issue a DNS-validated ACM cert in us-east-1 for `recipemate.me` + `www.recipemate.me`
- [x] Add `domain_names` + the cert to the `WebStack` distribution; Route 53 aliases to CloudFront
- [x] Issue a regional ACM cert in us-east-2 for `api.recipemate.me`
- [x] Add an API Gateway v2 custom domain + mapping in `ApiStack`; Route 53 alias to the API domain
- [x] Cognito Hosted UI on `auth.recipemate.me`: cert, `UserPoolDomain`, Route 53 alias (ordering caveat documented)
- [x] Update `AuthStack` callback/logout URLs + `VITE_*` vars off localhost
- [ ] (Optional) SES domain verification + DKIM/SPF/DMARC — **not implemented**, out of scope: task said "(Optional)" and no SES stack exists yet; left unchecked rather than guessing at a mail-sending setup nobody asked for.
- [ ] Confirm cert auto-renewal and WAF (TASK-8.6) attaches to the aliased distribution — **cannot verify statically**. ACM auto-renewal for DNS-validated certs is AWS's default behavior (no CDK knob to "turn on"), so there's nothing to add in code, but confirming it actually renews requires a live deployed cert approaching expiry — a live-account check, not a static one. TASK-8.6 (WAF) hasn't been implemented yet either (separate task), so there's no WAF to attach yet.

## `cdk synth` results (expected limitation — no AWS credentials in this environment)

This environment has no configured AWS credentials and no `cdk.context.json`
cache for a real `recipemate.me` hosted zone lookup.

- `python -m py_compile` on every touched file: **clean**, no syntax/import errors
  (`app.py`, `config.py`, `stacks/domain_stack.py`, `stacks/web_stack.py`,
  `stacks/api_stack.py`, `stacks/auth_stack.py`, and all other stacks in
  `stacks/`).
- `cdk synth -c env=prod RecipeMate-Prod-Database RecipeMate-Prod-Storage
  RecipeMate-Prod-Secrets RecipeMate-Prod-Queue RecipeMate-Prod-Cache
  RecipeMate-Prod-PipelineOidc` — the **unaffected** stacks (no TASK-8.9
  code at all) fail with the *same* `ERROR Need to perform AWS calls for
  account 222222222222, but no credentials have been configured` on
  `RecipeMate-Prod-Database` and `RecipeMate-Prod-Cache` (both pre-existing,
  due to AZ-count lookups unrelated to this change) — **this failure mode
  pre-exists this change** and the app still loads and synthesizes cleanly up
  to that AWS-call boundary, proving the app's wiring (imports, stack
  construction order, context plumbing) is intact independent of TASK-8.9.
- `cdk synth -c env=prod RecipeMate-Prod-Web RecipeMate-Prod-Api
  RecipeMate-Prod-Auth RecipeMate-Prod-Domain` — fails on exactly
  `RecipeMate-Prod-Domain` (the `HostedZone.from_lookup` call) and
  `RecipeMate-Prod-Api` (its own `api.recipemate.me` cert's DNS validation,
  which also needs the zone) with the identical "no credentials" error —
  this is the **expected, documented TASK-8.9 limitation**, not a code
  defect.
  - `RecipeMate-Prod-Web` and `RecipeMate-Prod-Auth` **synthesized
    successfully** in that same run and produced full CloudFormation
    templates (`cdk.out/RecipeMate-Prod-Web.template.json`,
    `RecipeMate-Prod-Auth.template.json`), including the new resources:
    `WebStack`: `ApexAliasA`, `ApexAliasAAAA`, `WwwAliasA`, `WwwAliasAAAA`,
    plus the CloudFront distribution with the domain wiring.
    `AuthStack`: `HostedUiDomain`, `HostedUiDomainCloudFrontDomainName`
    (Cognito's own lookup custom resource), `AuthAlias`.
  - This confirms the cross-region reference plumbing
    (`cross_region_references=True` on `DomainStack`/`WebStack`/
    `AuthStack`/`ApiStack`) is structurally correct — CDK accepted the
    cross-stack, cross-region token references and only blocked on the two
    calls that need real AWS APIs (zone lookup, cert DNS validation),
    exactly as expected.

**To actually run this for real**: deploy with real AWS credentials and the
`recipemate.me` zone already created in Route 53
(`cdk deploy --all -c env=prod`, or targeted stacks in dependency order:
`Domain` → `Web`/`Auth`/`Api` → the rest). The CDK CLI performs the
`HostedZone.from_lookup` and `Certificate` DNS-validation context resolution
itself at deploy time using the caller's live credentials; this is not
something that can be faked or stubbed from this sandbox per the task's
explicit instruction not to fabricate AWS credentials.

## Not deployed

No `cdk deploy` was run. No AWS resources were created or modified.
