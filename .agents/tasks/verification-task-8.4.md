# Verification — TASK-8.4 (feat/task-8-4-pipeline)

Unified CodePipeline (backend + frontend) on CDK. This note records the exact
commands run and their outcomes.

## Environment

- CDK app interpreter: the main repo's `/home/dr1ftp1n/recipemate/infra/.venv`
  Python (aws-cdk-lib 2.144.0, constructs 10.3.0 — same pinned deps as the
  rest of the stack). The worktree has no `infra/.venv` of its own; the code
  under test is the worktree copy (`PipelineStack`, the `ApiStack`/
  `DatabaseStack` property additions), run through that interpreter.
- Node/CDK CLI: `$HOME/.local/node/bin` on `PATH` (Node v20.18.1, CDK CLI
  2.1144.0). Not on the default PATH for this session; exported explicitly
  for every command below. (Node 20 prints an EOL advisory banner on every
  invocation — not an error, ignored.)
- No `pip install --target` scratch install was needed: `aws_codepipeline`,
  `aws_codepipeline_actions`, `aws_codebuild`, `aws_codestarconnections`, and
  `aws_ssm` are submodules of the already-pinned `aws-cdk-lib` monolith
  package, confirmed importable before writing any stack code:
  ```
  .venv/bin/python -c "from aws_cdk import aws_codepipeline, aws_codepipeline_actions, aws_codebuild, aws_codestarconnections, aws_ssm; print('ok')"
  # -> ok
  ```

## 1. cdk synth — Pipeline stack (no AWS-credential context lookup)

`PipelineStack` does no account/AZ context lookup itself (unlike `ApiStack`'s
VPC, which needs real credentials — the same pre-existing issue documented in
TASK-8.3's verification note). It synths standalone:

```
export PATH="$HOME/.local/node/bin:$PATH"
cd infra
cdk synth --app ".venv/bin/python app.py" RecipeMate-Staging-Pipeline
```

Result: **exit 0**. Template contains:

- 5 `AWS::CodeBuild::Project` resources: backend build (docker, privileged),
  frontend build (npm), pytest, backend deploy (alembic + ECS + health poll,
  VPC-attached), frontend deploy (s3 sync + CloudFront invalidation).
- 1 `AWS::CodePipeline::Pipeline` with stages Source → Build (2 parallel
  actions) → Test → DeployBackend → DeployFrontend.
- 1 `AWS::S3::Bucket` (CodePipeline's own artifact bucket) + policy.
- 12 `AWS::IAM::Role` / 13 `AWS::IAM::Policy` — all scoped to specific
  resource ARNs (ECR repo grant_pull_push, DB secret grant_read, ECS
  `UpdateService`/`DescribeServices` scoped to the one service ARN, ALB
  `DescribeTargetHealth` scoped to the one target group ARN, S3
  grant_read_write/grant_delete scoped to the one bucket, CloudFront
  invalidation scoped to the one distribution ARN, SSM
  `GetParametersByPath`/`GetParameters` scoped to the `/recipemate/<env>/
  frontend/*` prefix). No `Resource: "*"` on any of the task-specific
  statements (the only account-wide action is `ecr:GetAuthorizationToken` on
  `*`, which AWS requires to be unscoped).

### Context-override sanity check

```
cdk synth --app ".venv/bin/python app.py" RecipeMate-Staging-Pipeline \
    -c githubRepo=h4n70n/recipemate \
    -c codeStarConnectionArn=arn:aws:codestar-connections:us-east-2:111111111111:connection/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee
```

Exit 0. Confirmed in the rendered template:
- `FullRepositoryId: h4n70n/recipemate`
- `ConnectionArn: arn:aws:codestar-connections:us-east-2:111111111111:connection/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee`

So both CDK context keys (`githubRepo`, `codeStarConnectionArn`) flow through
to the source action as documented.

## 2. Full-tree synth (python app.py fallback)

Exercises every stack including the new `PipelineStack`'s cross-stack wiring
(`ecr_repo`, `cluster`, `service`, `target_group` from `ApiStack`; `vpc`,
`secret` from `DatabaseStack`; `bucket`, `distribution` from `WebStack`)
without the real-credential AZ lookup `ApiStack`'s VPC needs:

```
cd infra && .venv/bin/python app.py
```

Result: **exit 0**. Wrote every stack template to `infra/cdk.out/`, including
`RecipeMate-Staging-Pipeline.template.json` (51657 bytes) alongside all
pre-existing stacks (Api, Auth, Cache, Database, PipelineOidc, Queue, Secrets,
Storage, Web) — confirming the new stack composes cleanly with the full app
and introduces no cross-stack cyclic reference.

**Cyclic-reference issue found and fixed during implementation:** an earlier
version of `PipelineStack` added an ingress rule directly to
`DatabaseStack`'s DB security group (to let the migration CodeBuild job reach
RDS), and separately provisioned the VPC's interface endpoints from inside
`PipelineStack`. Both made `DatabaseStack` depend on `PipelineStack`, which
combined with the existing `ApiStack -> DatabaseStack` (db_secret) and the
new `PipelineStack -> ApiStack` (ecr_repo) edges, formed a cycle CDK refused
to synth (`RuntimeError: ... would create a cyclic reference`). Fixed by:
- Not adding a dedicated ingress rule at all — `DatabaseStack`'s existing
  `DbSecurityGroup` already allows port 5432 from the whole VPC CIDR, so the
  migration job's own security group only needs `allow_all_outbound` (no new
  edge into `DatabaseStack`).
- Moving the VPC endpoint provisioning (S3 gateway + Secrets Manager/ECS/
  ELB/CloudWatch Logs/STS/CodeBuild interface endpoints) into `DatabaseStack`
  itself, since it owns the VPC — a consumer stack should never write into a
  construct tree it only borrows a reference from.

## 3. Leaked-value grep

```
grep -rniE "change-me-in-production|sk-[A-Za-z0-9]{10,}" cdk.out/*.template.json
```

Result: **no matches** (grep exit 1) across all 10 synthesized templates,
including the new Pipeline template.

## 4. Python test suite

```
.venv/bin/python -m pytest -q   # from the worktree root
```

Result: **303 passed** (unchanged from the TASK-8.3 baseline — this task only
touched `infra/` and `.github/workflows/`, no `app/` or `tests/` changes).

## Not run (by design — constraints)

- `cdk deploy` — not run. No AWS resources were created or modified.
- No live AWS API calls that create resources.
- The CodeStar Connection itself was not created (requires a one-time manual
  console/CLI authorization handshake — documented in
  `docs/configuration.md` under "CodePipeline source: CodeStar Connection to
  GitHub").

## Manual follow-up required before this pipeline can run for real

1. Create the CodeStar Connection to GitHub (console handshake) and pass its
   ARN via `-c codeStarConnectionArn=<arn>`.
2. Populate the `/recipemate/<env>/frontend/VITE_*` SSM `String` parameters
   (see `docs/configuration.md`).
3. `cdk deploy` the `*-Pipeline` stack per environment once 1–2 are done.
