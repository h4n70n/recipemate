"""
PipelineStack: a single CodePipeline that builds, tests, and deploys both the
backend (Flask API on ECS Fargate) and the frontend (Vite/React SPA) on every
push to ``main``. GitHub remains source-only — it holds no deploy credentials
and runs no deploy job (see TASK-8.4).

Stages:

  1. **Source** — GitHub via a CodeStar Connection (``main`` branch only). The
     connection itself is created out-of-band (console "Pending" handshake);
     its ARN is supplied via CDK context (``codeStarConnectionArn``).
  2. **Build** — two CodeBuild projects run in parallel:
       - ``BackendBuild``: ``docker build``, tag the image with the commit SHA
         *and* ``latest``, push both tags to the ``ApiStack`` ECR repository.
       - ``FrontendBuild``: ``npm ci && npm run typecheck && npm run build`` in
         ``frontend/``, producing ``frontend/dist`` as a pipeline artifact.
  3. **Test** — ``pytest`` against the backend source. A red suite fails the
     pipeline before anything is deployed.
  4. **DeployBackend** — a CodeBuild project (running inside the database VPC
     so it can reach RDS) that runs ``alembic upgrade head``, calls
     ``ecs update-service --force-new-deployment``, then polls
     ``elbv2 describe-target-health`` until the ALB target group reports
     healthy targets (or times out).
  5. **DeployFrontend** — ``aws s3 sync frontend/dist`` to the ``WebStack``
     bucket with ``--delete``, then a CloudFront invalidation.
  6. **PromoteToProd** (prod pipeline only) — a manual approval action gates a
     second pass through DeployBackend/DeployFrontend against the prod stacks.

This CDK app defines one `PipelineStack` per environment (staging, prod); the
staging pipeline auto-deploys on every push to `main`, and reaching "prod" env
resources requires the manual approval action.
"""
from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import (
    Duration,
    Stack,
    aws_codebuild as codebuild,
    aws_codepipeline as codepipeline,
    aws_codepipeline_actions as cpactions,
    aws_ec2 as ec2,
    aws_ecr as ecr,
    aws_ecs as ecs,
    aws_elasticloadbalancingv2 as elbv2,
    aws_iam as iam,
    aws_s3 as s3,
    aws_secretsmanager as secretsmanager,
)
from constructs import Construct


class PipelineStack(Stack):
    """
    Creates the unified backend+frontend CodePipeline for one environment.

    Cross-stack references (keyword-only), supplied by ``infra/app.py``:
      - ``ecr_repo``       – ``ApiStack.ecr_repo``, the backend image target.
      - ``ecs_cluster``    – ``ApiStack.cluster``.
      - ``ecs_service``    – ``ApiStack.service``, rolled on backend deploy.
      - ``alb_target_group`` – the ALB target group whose health gates the
        backend deploy stage (``ApiStack`` exposes the listener; this stack
        reads the first target group off it).
      - ``db_secret``      – ``DatabaseStack.secret``, for ``alembic`` to build
        ``DATABASE_URL`` inside the migration CodeBuild job.
      - ``db_vpc`` – ``DatabaseStack.vpc``, so the migration job can run
        inside the VPC and reach RDS. No additional security-group wiring is
        needed: ``DatabaseStack``'s DB security group already allows port
        5432 from the whole VPC CIDR.
      - ``web_bucket``     – ``WebStack.bucket``, the frontend deploy target.
      - ``web_distribution_id`` – ``WebStack.distribution.distribution_id``.
      - ``require_approval`` – when True, inserts a manual-approval action
        before this stack's deploy stages (used for the prod pipeline).

    CDK context:
      - ``codeStarConnectionArn`` – ARN of the CodeStar Connection to GitHub.
        The connection must already exist and be in the "Available" state
        (created once via the console/CLI handshake that authorizes GitHub —
        this is NOT created by CDK). Falls back to a documented placeholder
        so ``cdk synth`` works without it; ``cdk deploy`` of this stack
        requires the real ARN.
      - ``githubRepo`` – ``owner/name`` of the GitHub repository (reused from
        ``PipelineOidcStack``/``WebStack`` context key).
      - ``githubBranch`` – branch to track (default ``main``).
    """

    #: Documented placeholder so synth never crashes when the connection has
    #: not been created yet. ``cdk deploy`` of this stack with the placeholder
    #: still in place fails at the CodeStarConnectionsSourceAction with a
    #: clear "connection not found" error — intentional, not silent.
    DEFAULT_CODESTAR_CONNECTION_ARN: str = (
        "arn:aws:codestar-connections:us-east-2:111111111111:connection/"
        "00000000-0000-0000-0000-000000000000"
    )
    DEFAULT_GITHUB_REPO: str = "your-org/recipemate"

    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        ecr_repo: ecr.Repository,
        ecs_cluster: ecs.Cluster,
        ecs_service: ecs.FargateService,
        alb_target_group: elbv2.ApplicationTargetGroup,
        db_secret: secretsmanager.ISecret,
        db_vpc: ec2.Vpc,
        web_bucket: s3.Bucket,
        web_distribution_id: str,
        env_name: str,
        require_approval: bool = False,
        vite_ssm_prefix: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, id, **kwargs)

        self._env_name = env_name

        github_repo = (
            self.node.try_get_context("githubRepo") or self.DEFAULT_GITHUB_REPO
        )
        github_branch = self.node.try_get_context("githubBranch") or "main"
        connection_arn = (
            self.node.try_get_context("codeStarConnectionArn")
            or self.DEFAULT_CODESTAR_CONNECTION_ARN
        )
        owner, _, repo_name = github_repo.partition("/")

        # SSM parameter namespace the frontend build reads VITE_* config from.
        # Defaults to /recipemate/<env>/frontend/ so each environment has its
        # own set; see docs/configuration.md for the documented parameter
        # names this pipeline expects to already exist.
        self._vite_ssm_prefix = (
            vite_ssm_prefix or f"/recipemate/{env_name}/frontend"
        )

        # ------------------------------------------------------------------ #
        # Pipeline artifacts                                                  #
        # ------------------------------------------------------------------ #
        source_output = codepipeline.Artifact("Source")
        backend_build_output = codepipeline.Artifact("BackendBuild")
        frontend_build_output = codepipeline.Artifact("FrontendBuild")

        # ------------------------------------------------------------------ #
        # Source stage — GitHub via CodeStar Connection, main branch only     #
        # ------------------------------------------------------------------ #
        source_action = cpactions.CodeStarConnectionsSourceAction(
            action_name="GitHub_Source",
            owner=owner,
            repo=repo_name,
            branch=github_branch,
            connection_arn=connection_arn,
            output=source_output,
            # Pipeline is the deploy surface; GitHub holds no deploy creds.
            # trigger_on_push (default True) starts the pipeline on every
            # push to `branch` via the CodeStar Connection's webhook.
            trigger_on_push=True,
        )

        # ------------------------------------------------------------------ #
        # Build stage — backend (docker) + frontend (npm), in parallel        #
        # ------------------------------------------------------------------ #
        backend_build_project = codebuild.PipelineProject(
            self,
            "BackendBuildProject",
            project_name=f"{self.stack_name}-backend-build",
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxBuildImage.STANDARD_7_0,
                privileged=True,  # required for `docker build`
                compute_type=codebuild.ComputeType.MEDIUM,
            ),
            environment_variables={
                "ECR_REPO_URI": codebuild.BuildEnvironmentVariable(
                    value=ecr_repo.repository_uri
                ),
                "AWS_ACCOUNT_ID": codebuild.BuildEnvironmentVariable(
                    value=self.account
                ),
                "AWS_DEFAULT_REGION": codebuild.BuildEnvironmentVariable(
                    value=self.region
                ),
            },
            build_spec=codebuild.BuildSpec.from_object(
                {
                    "version": "0.2",
                    "phases": {
                        "pre_build": {
                            "commands": [
                                "COMMIT_SHA=$(echo $CODEBUILD_RESOLVED_SOURCE_VERSION | cut -c1-12)",
                                "echo $COMMIT_SHA > backend-commit-sha.txt",
                                "aws ecr get-login-password --region $AWS_DEFAULT_REGION "
                                "| docker login --username AWS --password-stdin "
                                "$AWS_ACCOUNT_ID.dkr.ecr.$AWS_DEFAULT_REGION.amazonaws.com",
                            ]
                        },
                        "build": {
                            "commands": [
                                "docker build -t $ECR_REPO_URI:$COMMIT_SHA -t $ECR_REPO_URI:latest .",
                            ]
                        },
                        "post_build": {
                            "commands": [
                                "docker push $ECR_REPO_URI:$COMMIT_SHA",
                                "docker push $ECR_REPO_URI:latest",
                            ]
                        },
                    },
                    "artifacts": {
                        "files": ["backend-commit-sha.txt"],
                    },
                }
            ),
        )
        ecr_repo.grant_pull_push(backend_build_project)

        frontend_build_project = codebuild.PipelineProject(
            self,
            "FrontendBuildProject",
            project_name=f"{self.stack_name}-frontend-build",
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxBuildImage.STANDARD_7_0,
                compute_type=codebuild.ComputeType.SMALL,
            ),
            # VITE_* build-time config is resolved from SSM at build time (see
            # the `ssm get-parameters-by-path` step below) rather than from
            # GitHub Actions `vars` — TASK-8.4's CI/CD migration requirement.
            # Non-secret config only; use `aws_ssm.StringParameter`, not
            # SecureString, for these (documented in docs/configuration.md).
            build_spec=codebuild.BuildSpec.from_object(
                {
                    "version": "0.2",
                    "phases": {
                        "install": {
                            "runtime-versions": {"nodejs": 20},
                        },
                        "pre_build": {
                            "commands": [
                                "cd frontend",
                                # Pull every VITE_* parameter under the env's SSM
                                # prefix into a .env file consumed by the Vite
                                # build. One `get-parameters-by-path` call keeps
                                # this step working as parameters are added
                                # without editing the buildspec.
                                f'aws ssm get-parameters-by-path --path "{self._vite_ssm_prefix}" '
                                "--query 'Parameters[*].[Name,Value]' --output text "
                                "| while read -r name value; do "
                                'echo "$(basename "$name")=$value" >> .env.production; '
                                "done",
                                "npm ci",
                            ]
                        },
                        "build": {
                            "commands": [
                                "npm run typecheck",
                                "npm run build",
                            ]
                        },
                    },
                    "artifacts": {
                        "base-directory": "frontend/dist",
                        "files": ["**/*"],
                    },
                }
            ),
        )
        frontend_build_project.add_to_role_policy(
            iam.PolicyStatement(
                sid="ReadFrontendSsmConfig",
                actions=["ssm:GetParametersByPath", "ssm:GetParameters"],
                resources=[
                    f"arn:aws:ssm:{self.region}:{self.account}:parameter"
                    f"{self._vite_ssm_prefix}/*"
                ],
            )
        )

        backend_build_action = cpactions.CodeBuildAction(
            action_name="Backend_Build",
            project=backend_build_project,
            input=source_output,
            outputs=[backend_build_output],
        )
        frontend_build_action = cpactions.CodeBuildAction(
            action_name="Frontend_Build",
            project=frontend_build_project,
            input=source_output,
            outputs=[frontend_build_output],
        )

        # ------------------------------------------------------------------ #
        # Test stage — pytest; a red suite stops the pipeline here           #
        # ------------------------------------------------------------------ #
        test_project = codebuild.PipelineProject(
            self,
            "TestProject",
            project_name=f"{self.stack_name}-pytest",
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxBuildImage.STANDARD_7_0,
                compute_type=codebuild.ComputeType.SMALL,
            ),
            build_spec=codebuild.BuildSpec.from_object(
                {
                    "version": "0.2",
                    "phases": {
                        "install": {
                            "runtime-versions": {"python": 3.11},
                            "commands": [
                                "pip install --upgrade pip",
                                "pip install -r requirements.txt -r requirements-dev.txt",
                            ],
                        },
                        "build": {
                            # Unit/integration tests run against the in-memory
                            # SQLite app fixture (tests/conftest.py) — no live
                            # Postgres/Redis needed in CI. A red suite returns
                            # non-zero and CodeBuild fails the action, which
                            # fails the pipeline before any deploy stage runs.
                            "commands": ["pytest"]
                        },
                    },
                }
            ),
        )
        test_action = cpactions.CodeBuildAction(
            action_name="Pytest",
            project=test_project,
            input=source_output,
        )

        # ------------------------------------------------------------------ #
        # DeployBackend stage — alembic migrate, roll ECS, wait for healthy  #
        # ------------------------------------------------------------------ #
        # Runs inside the database VPC (isolated subnets have no NAT/IGW;
        # DatabaseStack provisions the VPC endpoints this job needs — see
        # DatabaseStack). No dedicated ingress rule is required: the DB
        # security group already allows port 5432 from the entire VPC CIDR
        # (DatabaseStack.DbSecurityGroup), and this job's own security group
        # only needs outbound access, which CDK's default allow-all-outbound
        # security group provides. Adding a rule to DatabaseStack's security
        # group from here would make DatabaseStack depend on this stack,
        # which — combined with ApiStack depending on DatabaseStack (db
        # secret) and this stack depending on ApiStack (ECR repo) — would be
        # a cyclic cross-stack reference.
        backend_deploy_sg = ec2.SecurityGroup(
            self,
            "BackendDeploySecurityGroup",
            vpc=db_vpc,
            description="CodeBuild migration job -> RDS (outbound only; "
            "DbSecurityGroup already allows the whole VPC CIDR on 5432)",
            allow_all_outbound=True,
        )

        backend_deploy_project = codebuild.PipelineProject(
            self,
            "BackendDeployProject",
            project_name=f"{self.stack_name}-backend-deploy",
            vpc=db_vpc,
            subnet_selection=ec2.SubnetSelection(
                subnet_type=ec2.SubnetType.PRIVATE_ISOLATED
            ),
            security_groups=[backend_deploy_sg],
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxBuildImage.STANDARD_7_0,
                compute_type=codebuild.ComputeType.SMALL,
            ),
            environment_variables={
                "ECS_CLUSTER": codebuild.BuildEnvironmentVariable(
                    value=ecs_cluster.cluster_name
                ),
                "ECS_SERVICE": codebuild.BuildEnvironmentVariable(
                    value=ecs_service.service_name
                ),
                "TARGET_GROUP_ARN": codebuild.BuildEnvironmentVariable(
                    value=alb_target_group.target_group_arn
                ),
                "DB_SECRET_ARN": codebuild.BuildEnvironmentVariable(
                    value=db_secret.secret_arn
                ),
            },
            build_spec=codebuild.BuildSpec.from_object(
                {
                    "version": "0.2",
                    "phases": {
                        "install": {
                            "runtime-versions": {"python": 3.11},
                            "commands": [
                                "pip install --upgrade pip",
                                "pip install -r requirements.txt",
                            ],
                        },
                        "build": {
                            "commands": [
                                # Compose DATABASE_URL from the RDS secret's
                                # individual fields (same shape app/config.py
                                # reads) rather than relying on a ready-made
                                # URL field, which the secret does not have.
                                "SECRET_JSON=$(aws secretsmanager get-secret-value "
                                "--secret-id $DB_SECRET_ARN --query SecretString --output text)",
                                "DB_USER=$(echo $SECRET_JSON | python3 -c \"import sys,json;print(json.load(sys.stdin)['username'])\")",
                                "DB_PASSWORD=$(echo $SECRET_JSON | python3 -c \"import sys,json;import urllib.parse;print(urllib.parse.quote(json.load(sys.stdin)['password'], safe=''))\")",
                                "DB_HOST=$(echo $SECRET_JSON | python3 -c \"import sys,json;print(json.load(sys.stdin)['host'])\")",
                                "DB_PORT=$(echo $SECRET_JSON | python3 -c \"import sys,json;print(json.load(sys.stdin)['port'])\")",
                                "DB_NAME=$(echo $SECRET_JSON | python3 -c \"import sys,json;print(json.load(sys.stdin)['dbname'])\")",
                                "export DATABASE_URL=\"postgresql+psycopg2://${DB_USER}:${DB_PASSWORD}@${DB_HOST}:${DB_PORT}/${DB_NAME}\"",
                                "alembic upgrade head",
                                # Force a new deployment so ECS pulls the
                                # freshly pushed `:latest` image.
                                "aws ecs update-service --cluster $ECS_CLUSTER "
                                "--service $ECS_SERVICE --force-new-deployment "
                                ">/dev/null",
                                # Poll the ALB target group until every
                                # registered target is healthy, or time out.
                                "for i in $(seq 1 30); do "
                                "UNHEALTHY=$(aws elbv2 describe-target-health "
                                "--target-group-arn $TARGET_GROUP_ARN "
                                "--query \"length(TargetHealthDescriptions[?TargetHealth.State!='healthy'])\" "
                                "--output text); "
                                'if [ "$UNHEALTHY" = "0" ]; then echo "Target group healthy"; break; fi; '
                                "echo \"Waiting for target group ($UNHEALTHY unhealthy)...\"; sleep 20; "
                                'if [ "$i" = "30" ]; then echo "Timed out waiting for healthy targets"; exit 1; fi; '
                                "done",
                            ]
                        },
                    },
                }
            ),
        )
        db_secret.grant_read(backend_deploy_project)
        backend_deploy_project.add_to_role_policy(
            iam.PolicyStatement(
                sid="EcsRollService",
                actions=["ecs:UpdateService", "ecs:DescribeServices"],
                resources=[ecs_service.service_arn],
            )
        )
        backend_deploy_project.add_to_role_policy(
            iam.PolicyStatement(
                sid="AlbTargetHealth",
                actions=["elasticloadbalancing:DescribeTargetHealth"],
                resources=[alb_target_group.target_group_arn],
            )
        )

        backend_deploy_action = cpactions.CodeBuildAction(
            action_name="Backend_Deploy",
            project=backend_deploy_project,
            input=source_output,
        )

        # ------------------------------------------------------------------ #
        # DeployFrontend stage — S3 sync + CloudFront invalidation           #
        # ------------------------------------------------------------------ #
        frontend_deploy_project = codebuild.PipelineProject(
            self,
            "FrontendDeployProject",
            project_name=f"{self.stack_name}-frontend-deploy",
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxBuildImage.STANDARD_7_0,
                compute_type=codebuild.ComputeType.SMALL,
            ),
            environment_variables={
                "WEB_BUCKET": codebuild.BuildEnvironmentVariable(
                    value=web_bucket.bucket_name
                ),
                "DISTRIBUTION_ID": codebuild.BuildEnvironmentVariable(
                    value=web_distribution_id
                ),
            },
            build_spec=codebuild.BuildSpec.from_object(
                {
                    "version": "0.2",
                    "phases": {
                        "build": {
                            "commands": [
                                "aws s3 sync . s3://$WEB_BUCKET --delete",
                                "aws cloudfront create-invalidation "
                                "--distribution-id $DISTRIBUTION_ID --paths '/*'",
                            ]
                        },
                    },
                }
            ),
        )
        web_bucket.grant_read_write(frontend_deploy_project)
        web_bucket.grant_delete(frontend_deploy_project)
        frontend_deploy_project.add_to_role_policy(
            iam.PolicyStatement(
                sid="CloudFrontInvalidation",
                actions=[
                    "cloudfront:CreateInvalidation",
                    "cloudfront:GetInvalidation",
                ],
                resources=[
                    f"arn:aws:cloudfront::{self.account}:distribution/"
                    f"{web_distribution_id}"
                ],
            )
        )

        frontend_deploy_action = cpactions.CodeBuildAction(
            action_name="Frontend_Deploy",
            project=frontend_deploy_project,
            input=frontend_build_output,
        )

        # ------------------------------------------------------------------ #
        # Stage assembly                                                      #
        # ------------------------------------------------------------------ #
        stages = [
            codepipeline.StageProps(
                stage_name="Source", actions=[source_action]
            ),
            codepipeline.StageProps(
                stage_name="Build",
                actions=[backend_build_action, frontend_build_action],
            ),
            codepipeline.StageProps(stage_name="Test", actions=[test_action]),
        ]

        if require_approval:
            # Prod pipelines gate every promotion behind a human. The approval
            # action sits before both deploy actions so nothing touches prod
            # resources until it is clicked.
            approval_action = cpactions.ManualApprovalAction(
                action_name="PromoteToProd",
                additional_information=(
                    "Approve to deploy the backend image and frontend build "
                    f"that just passed tests to the {env_name} environment."
                ),
            )
            stages.append(
                codepipeline.StageProps(
                    stage_name="Approval", actions=[approval_action]
                )
            )

        stages.append(
            codepipeline.StageProps(
                stage_name="DeployBackend", actions=[backend_deploy_action]
            )
        )
        stages.append(
            codepipeline.StageProps(
                stage_name="DeployFrontend", actions=[frontend_deploy_action]
            )
        )

        self._pipeline = codepipeline.Pipeline(
            self,
            "Pipeline",
            pipeline_name=f"{self.stack_name}-pipeline",
            stages=stages,
            cross_account_keys=False,
        )

        # ------------------------------------------------------------------ #
        # Outputs                                                             #
        # ------------------------------------------------------------------ #
        cdk.CfnOutput(
            self,
            "PipelineName",
            value=self._pipeline.pipeline_name,
            description="CodePipeline name",
        )
        cdk.CfnOutput(
            self,
            "ViteSsmPrefix",
            value=self._vite_ssm_prefix,
            description=(
                "SSM parameter path prefix the frontend build reads VITE_* "
                "config from (StringParameter, non-secret). Expected names: "
                f"{self._vite_ssm_prefix}/VITE_API_BASE_URL, "
                f"{self._vite_ssm_prefix}/VITE_COGNITO_USER_POOL_ID, "
                f"{self._vite_ssm_prefix}/VITE_COGNITO_CLIENT_ID, "
                f"{self._vite_ssm_prefix}/VITE_COGNITO_DOMAIN, "
                f"{self._vite_ssm_prefix}/VITE_COGNITO_REGION, "
                f"{self._vite_ssm_prefix}/VITE_REDIRECT_SIGN_IN, "
                f"{self._vite_ssm_prefix}/VITE_REDIRECT_SIGN_OUT"
            ),
        )

    # ---------------------------------------------------------------------- #
    # Public properties                                                       #
    # ---------------------------------------------------------------------- #

    @property
    def pipeline(self) -> codepipeline.Pipeline:
        """The CodePipeline orchestrating backend + frontend build/test/deploy."""
        return self._pipeline
