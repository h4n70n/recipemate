# Verification note — TASK-8.10 iOS enablement (backend-side)

Branch: `feat/task-8-10-ios-enablers`. Worktree:
`/home/dr1ftp1n/.kiro/crew/scratch/runtime-7b9e9a3c/recipemate-worktrees/task-8-10-ios-enablers`.
Nothing in `/home/dr1ftp1n/recipemate` was modified by this task (an earlier
accidental edit to the main repo's gitignored `.kiro/specs/recipemate/tasks.md`
was caught and reverted to its original content before finishing).

## What was implemented

1. **`POST /devices` / `DELETE /devices`** — `app/routes/devices.py`,
   `app/schemas/device.py`, `app/models/device.py`,
   `migrations/versions/007_create_devices_table.py`. One APNs token per
   `(user_id, platform)` (unique constraint), `platform` fixed to `"ios"` for
   now via a `Literal` type. Re-`POST`ing for a platform the caller already
   registered updates the stored token in place (201 new / 200 refresh) —
   this is the token-refresh mechanism; `DELETE /devices` deregisters and is
   idempotent (always 204). Registered as `devices_bp` in `app/__init__.py`.
2. **CDK: SNS notifications topic + conditional APNs platform application**
   — `infra/stacks/queue_stack.py`. A `NotificationsTopic` SNS topic is
   always created and wired into both the extraction Lambda and the DLQ
   Lambda's `SNS_NOTIFICATIONS_TOPIC_ARN` env var (replacing the old
   context-only `snsNotificationsTopicArn` passthrough), with
   `grant_publish` on both functions. An `AWS::SNS::PlatformApplication` is
   created **conditionally**, only when `-c apnsCertificateSecretArn=...` and
   `-c apnsPrivateKeySecretArn=...` (both Secrets Manager ARNs) are supplied
   at synth/deploy time — mirrors `AuthStack`'s existing conditional
   Sign-in-with-Apple pattern. Defaults to the `APNS_SANDBOX` platform
   (`-c apnsUseSandbox=false` for prod). The certificate/key are pulled from
   Secrets Manager via `secret_value.unsafe_unwrap()`, which CDK renders as a
   CloudFormation dynamic reference (`{{resolve:secretsmanager:...}}`) — the
   real PEM/.p8 content never appears in the synthesized template or CDK
   context. `AWS::SNS::PlatformApplication` has no typed L1 construct in this
   pinned CDK version (`aws-cdk-lib==2.144.0`'s `aws_cdk.aws_sns` exposes only
   Topic/Subscription `Cfn*` classes), so it's created via the generic
   `cdk.CfnResource` escape hatch with the CloudFormation type/properties
   given directly.
3. **iOS redirect scheme in `AuthStack`** — `infra/stacks/auth_stack.py`.
   Added `recipemate://callback` / `recipemate://logout` placeholders,
   always appended (de-duplicated) alongside whatever web callback/logout
   URLs the environment configures via `-c callbackUrls=...`/`-c
   logoutUrls=...` — so a future deploy with the real `recipemate.me` URLs
   (TASK-8.9) still keeps the iOS scheme without the caller having to
   remember to add it back.
4. **Tests** — `tests/devices/test_devices.py` (15 new tests): create,
   refresh-in-place, per-user isolation, validation (missing/empty token,
   unsupported platform, unknown field), auth requirement, deregister
   (idempotent, platform-scoped, isolated per user).
5. **Docs** — `docs/api.md` gained a *Devices* section documenting both
   endpoints, status codes, and the refresh/idempotent-delete semantics.
6. **Task tracking** — `.kiro/specs/recipemate/tasks.md` inside this worktree
   (the repo's `.kiro/` is gitignored, so this file isn't tracked by the main
   repo's git history either; it's force-added here so the status update
   travels with this branch). TASK-8.10's sub-bullets are checked off except
   "Register Apple credentials for prod," which stays unchecked with a note
   (see below).

## What remains manual (not checked off)

- [ ] **Register Apple credentials for prod to activate the conditional
  provider in `AuthStack`.** This requires a real Apple Developer Program
  account: a production APNs auth key (`.p8`) or certificate+key pair for
  push, and (separately) a Sign-in-with-Apple services ID/key for
  `AuthStack`'s existing conditional `UserPoolIdentityProviderApple`. Neither
  can be obtained or registered by this task — there is no Apple Developer
  account credential available in this environment. The CDK code path is
  ready on both sides (`AuthStack`'s pre-existing Apple context check;
  `QueueStack`'s new `apnsCertificateSecretArn`/`apnsPrivateKeySecretArn`
  context check) and was verified to synthesize cleanly **with** and
  **without** those values supplied (see below) — an operator with Apple
  Developer access only needs to generate the credentials, store them in
  Secrets Manager, and pass the ARNs/context values at deploy time.
- Actually delivering a push end-to-end (SNS `CreatePlatformEndpoint` per
  registered token, subscribing endpoints to the notifications topic) is
  explicitly out of scope per the task brief ("real Apple prod credentials
  can't be registered by this task") and is not attempted here.

## Test suite

```
pip install --target <scratch>/task8-10-pydeps -r requirements.txt -r requirements-dev.txt
PYTHONPATH=<scratch>/task8-10-pydeps python3 -m pytest -q
```

First run hit the documented pyOpenSSL/botocore `GEN_EMAIL` AttributeError on
collection (`tests/lambda/test_extract_handler.py`,
`tests/recipes/test_extract.py`, `tests/recipes/test_upload.py`,
`tests/services/test_thumbnails.py`). Fixed with:

```
pip install --target <scratch>/task8-10-pydeps --upgrade pyopenssl cryptography
```

Re-run result: **318 passed** (303 pre-existing + 15 new in
`tests/devices/test_devices.py`), 0 failed, 0 errors.

## `cdk synth`

No `cdk`/`node` on `PATH` in this sandbox by default, but a userspace Node
install already existed at `~/.local/node/bin` (per the user's environment
notes) — added to `PATH` for this check only, nothing installed globally.
`JSII_RUNTIME_PACKAGE_CACHE=disabled` was required to work around a jsii
package-cache permission check specific to this sandbox's directory
ownership (`/home` owned by a different uid than the running user) —
environmental, unrelated to this change.

```
cd infra
pip install --target <scratch>/task8-10-cdkdeps -r requirements.txt
PATH="$HOME/.local/node/bin:$PATH" \
  PYTHONPATH=<scratch>/task8-10-cdkdeps:<scratch>/task8-10-pydeps \
  JSII_RUNTIME_PACKAGE_CACHE=disabled \
  CDK_DEFAULT_ACCOUNT=123456789012 CDK_DEFAULT_REGION=us-east-2 \
  cdk synth --app "python3 app.py" -o <scratch>/cdk-out
```

Hit a **pre-existing** (not introduced by this change) failure first: the
`DatabaseStack`/`CacheStack`/`ApiStack` do an `availability-zones` context
lookup that needs either real AWS credentials or a pre-populated
`cdk.context.json` — confirmed pre-existing by `git stash`-ing all of this
task's changes and reproducing the identical error against the unmodified
branch tip. Added a throwaway `cdk.context.json` with dummy AZ values (local
to the synth check only, **not committed**, removed afterward) to get past
that unrelated gap:

```json
{
  "availability-zones:account=123456789012:region=us-east-2": ["us-east-2a", "us-east-2b"],
  "availability-zones:account=123456789012:region=us-east-1": ["us-east-1a", "us-east-1b"]
}
```

With that, `cdk synth` succeeded for **all 9 stacks**
(`RecipeMate-Staging-{Database,Storage,Secrets,Queue,Auth,Cache,Api,Web,PipelineOidc}`),
exit code 0. Verified by inspecting the synthesized templates:

- `RecipeMate-Staging-Queue.template.json`: contains exactly one
  `AWS::SNS::Topic` (`NotificationsTopic`) and a `NotificationsTopicArn`
  output; **no** `AWS::SNS::PlatformApplication` when no APNs context is
  given.
- Re-ran with `-c apnsCertificateSecretArn=arn:aws:secretsmanager:us-east-2:123456789012:secret:test-cert-AbCdEf -c apnsPrivateKeySecretArn=arn:aws:secretsmanager:us-east-2:123456789012:secret:test-key-GhIjKl`:
  the same template now contains an `AWS::SNS::PlatformApplication` resource
  with `"Platform": "APNS_SANDBOX"` — confirming the conditional wiring
  works both ways.
- `RecipeMate-Staging-Auth.template.json`: the `AWS::Cognito::UserPoolClient`
  resource's `CallbackURLs`/`LogoutURLs` are
  `["https://localhost:3000/callback", "recipemate://callback"]` and
  `["https://localhost:3000/logout", "recipemate://logout"]` respectively —
  confirming the iOS scheme is appended alongside the default web URL.

The scratch `cdk.context.json` was deleted after the check; it was never
committed.

## Files changed

```
 app/__init__.py                               |  2 +
 app/models/__init__.py                        |  2 +
 app/models/device.py                          | new
 app/models/user.py                            |  6 ++
 app/routes/devices.py                         | new
 app/schemas/device.py                         | new
 docs/api.md                                   | 47 +++++++++
 infra/stacks/auth_stack.py                    | ~20 (callback/logout urls)
 infra/stacks/queue_stack.py                   | ~140 (SNS topic + APNs app)
 migrations/versions/007_create_devices_table.py | new
 tests/devices/__init__.py                     | new
 tests/devices/test_devices.py                 | new (15 tests)
 .kiro/specs/recipemate/tasks.md (worktree-local, force-added) | checkboxes
 .agents/tasks/verification-note-task-8-10.md  | this file
```
