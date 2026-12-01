"""
ApiStack: ECS Fargate service, Application Load Balancer, API Gateway HTTP API,
and ECR repository for the RecipeMate Flask API.
"""
from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import (
    Duration,
    Stack,
    aws_ec2 as ec2,
    aws_ecr as ecr,
    aws_ecs as ecs,
    aws_elasticloadbalancingv2 as elbv2,
    aws_apigatewayv2 as apigwv2,
    aws_apigatewayv2_integrations as apigwv2_integrations,
    aws_certificatemanager as acm,
    aws_iam as iam,
    aws_logs as logs,
    aws_route53 as route53,
    aws_route53_targets as targets,
    aws_secretsmanager as secretsmanager,
    aws_wafv2 as wafv2,
)
from constructs import Construct

from stacks.cloudfront_waf_stack import _build_waf_rules


#: Documented defaults for the HTTP API default-route throttling. Conservative
#: initial values (steady-state rate + short-burst allowance) to be tuned
#: post-launch with a real load test. Overridable via the ``apiThrottleRate`` /
#: ``apiThrottleBurst`` CDK context keys.
DEFAULT_API_THROTTLE_RATE = 100
DEFAULT_API_THROTTLE_BURST = 200


class ApiStack(Stack):
    """
    Creates:
      - An ECR repository for the Flask API Docker image.
      - A VPC with public and private subnets for the ECS cluster and ALB.
      - An ECS Fargate cluster (no EC2 instances).
      - A Fargate task definition with the Flask API container (port 5000).
      - An ECS Fargate service whose desired task count is read from the
        ``apiDesiredCount`` CDK context key (1 staging / 2 prod; fallback 1),
        with auto-scaling (min = desired count, max 4) targeting 70% CPU
        utilisation. Sharing ``apiDesiredCount`` with MonitoringStack/OR-6
        keeps the running count and the below-desired alarm threshold in sync.
      - An Application Load Balancer (internet-facing) in front of the service.
      - An API Gateway HTTP API that proxies all traffic to the ALB.
      - (OR-5) Default-route throttling (burst + steady-state rate) on the HTTP
        API's auto-created ``$default`` stage. At the pinned aws-cdk-lib
        2.144.0, ``HttpApiProps`` exposes no throttle option for the
        auto-created default stage, so the throttle is set on the stage's
        underlying L1 ``CfnStage.default_route_settings``. Burst/rate are
        context-driven (``apiThrottleBurst`` / ``apiThrottleRate``) with
        documented defaults.
      - (OR-5) A **REGIONAL** (us-east-2) ``wafv2.CfnWebACL`` — AWS managed
        common rule set + an IP rate-based rule — associated with the HTTP API
        ``$default`` stage via ``CfnWebACLAssociation``. The REGIONAL scope and
        us-east-2 region are required for a WAF fronting a regional API Gateway
        stage. (Contrast the CloudFront-fronting WebACL, which MUST be
        ``scope="CLOUDFRONT"`` in us-east-1 — see
        :class:`~stacks.cloudfront_waf_stack.CloudFrontWafStack` and
        :class:`~stacks.web_stack.WebStack`.) The rate-based limit is
        context-driven (``wafRateLimit``) with a documented default and is the
        edge backstop for the app-level per-user limiter, which fails open on a
        Redis outage.
      - (OR-9) A regional (us-east-2) DNS-validated ACM certificate for
        ``api.recipemate.me``, an API Gateway v2 custom ``DomainName`` wired as
        the HTTP API's default domain mapping, and a Route 53 A alias record
        pointing ``api.recipemate.me`` at that custom domain. The certificate is
        issued in this stack's own region (NOT us-east-1): API Gateway v2
        regional custom domains require a cert in the same region as the API,
        unlike CloudFront which needs us-east-1. DNS validation (records written
        into the looked-up zone) gives automatic certificate renewal.

    Properties exposed for other stacks:
      - ``ecr_repo``        – the ECR Repository.
      - ``cluster``         – the ECS Cluster.
      - ``service``         – the ECS FargateService.
      - ``api``             – the API Gateway HttpApi.
      - ``api_web_acl``     – the REGIONAL (us-east-2) WAF WebACL associated
        with the HTTP API stage (OR-5).
      - ``alb``             – the Application Load Balancer fronting the
        service (consumed by MonitoringStack/OR-6 for the ELB 5xx alarm).
      - ``target_group``    – the ALB target group holding the Fargate tasks
        (consumed by MonitoringStack/OR-6 for unhealthy-host, per-target 5xx,
        and p95 target-response-time alarms).
      - ``task_definition`` – the Fargate task definition (so the CI pipeline
        can read its ARN family and re-register a new revision pinned to the
        immutable commit-SHA image tag).
      - ``task_role``       – the ECS task role (needed by the pipeline's
        ``iam:PassRole`` when it registers a new task-def revision).
      - ``execution_role``  – the ECS task execution role (likewise needed for
        ``iam:PassRole`` on re-register).

    Cross-stack references (keyword-only), supplied by ``infra/app.py``:
      - ``db_secret``     – DatabaseStack's RDS credentials secret. Its JSON has
        ``username``/``password``/``host``/``port``/``dbname`` fields injected
        individually (no ready-made URL); ``app/config.py`` composes the
        SQLAlchemy URL from them at runtime.
      - ``openai_secret`` – SecretsStack's OpenAI API key secret.
      - ``flask_secret``  – SecretsStack's Flask ``SECRET_KEY`` secret.

    All three are injected into the container with ``ecs.Secret`` so their
    values resolve at task start and never appear in the template.
    """

    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        db_secret: secretsmanager.ISecret | None = None,
        openai_secret: secretsmanager.ISecret | None = None,
        flask_secret: secretsmanager.ISecret | None = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, id, **kwargs)

        # ------------------------------------------------------------------ #
        # VPC — public subnets for ALB, private subnets for Fargate tasks    #
        # ------------------------------------------------------------------ #
        self._vpc = ec2.Vpc(
            self,
            "ApiVpc",
            ip_addresses=ec2.IpAddresses.cidr("10.1.0.0/16"),
            max_azs=2,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="Public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24,
                ),
                ec2.SubnetConfiguration(
                    name="Private",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=24,
                ),
            ],
            nat_gateways=1,
        )

        # ------------------------------------------------------------------ #
        # ECR Repository                                                      #
        # ------------------------------------------------------------------ #
        self._ecr_repo = ecr.Repository(
            self,
            "ApiRepository",
            repository_name=f"{self.stack_name.lower()}-flask-api",
            # OWASP A08/A06 (TASK-8.8): scan every pushed image for known CVEs
            # in OS packages before it is ever rolled to the Fargate service.
            image_scan_on_push=True,
            # Keep the last 10 images; remove untagged images after 1 day.
            lifecycle_rules=[
                ecr.LifecycleRule(
                    description="Retain last 10 tagged images",
                    max_image_count=10,
                    tag_status=ecr.TagStatus.TAGGED,
                    # A TAGGED rule must declare which tags it matches; a single
                    # "*" pattern matches every tagged image so the rule keeps
                    # the most recent 10 regardless of tag.
                    tag_pattern_list=["*"],
                    rule_priority=1,
                ),
                ecr.LifecycleRule(
                    description="Expire untagged images after 1 day",
                    max_image_age=Duration.days(1),
                    tag_status=ecr.TagStatus.UNTAGGED,
                    rule_priority=2,
                ),
            ],
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )

        # ------------------------------------------------------------------ #
        # ECS Cluster                                                         #
        # ------------------------------------------------------------------ #
        self._cluster = ecs.Cluster(
            self,
            "ApiCluster",
            vpc=self._vpc,
            cluster_name=f"{self.stack_name}-cluster",
            # No EC2 capacity — Fargate only.
            container_insights=True,
        )

        # ------------------------------------------------------------------ #
        # CloudWatch Log Group for the container                              #
        # ------------------------------------------------------------------ #
        log_group = logs.LogGroup(
            self,
            "ApiLogGroup",
            log_group_name=f"/ecs/{self.stack_name}-flask-api",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=cdk.RemovalPolicy.DESTROY,
        )

        # ------------------------------------------------------------------ #
        # Task Execution Role (allows ECR pulls and CloudWatch log writes)   #
        # ------------------------------------------------------------------ #
        execution_role = self._execution_role = iam.Role(
            self,
            "TaskExecutionRole",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AmazonECSTaskExecutionRolePolicy"
                )
            ],
        )

        # ------------------------------------------------------------------ #
        # Task Role (application-level AWS permissions)                      #
        # ------------------------------------------------------------------ #
        task_role = self._task_role = iam.Role(
            self,
            "TaskRole",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
        )

        # Scope Secrets Manager access to exactly the three secrets this task
        # reads (DB credentials, OpenAI key, Flask signing key) rather than the
        # broad "*" that was here before — OWASP A01, least privilege
        # (TASK-8.8). ``grant_read`` below adds the resource-scoped statement
        # per secret; the explicit statement here keeps the intent visible and
        # covers only the ARNs that were threaded in. The previous
        # ``AmazonSSMReadOnlyAccess`` managed policy was dropped: nothing in the
        # app reads SSM parameters (verified via grep of ``app/``). If an SSM
        # read is added later, grant it narrowly here rather than reattaching
        # the broad managed policy.
        injected_secrets = [
            secret
            for secret in (db_secret, openai_secret, flask_secret)
            if secret is not None
        ]
        for secret in injected_secrets:
            secret.grant_read(task_role)
        if injected_secrets:
            task_role.add_to_policy(
                iam.PolicyStatement(
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[secret.secret_arn for secret in injected_secrets],
                )
            )

        # ------------------------------------------------------------------ #
        # Fargate Task Definition (staging sizing: 256 CPU, 512 MiB)         #
        # ------------------------------------------------------------------ #
        self._task_definition = ecs.FargateTaskDefinition(
            self,
            "ApiTaskDefinition",
            cpu=256,
            memory_limit_mib=512,
            execution_role=execution_role,
            task_role=task_role,
        )

        # ------------------------------------------------------------------ #
        # Container secrets — resolved from Secrets Manager at task start.    #
        #                                                                     #
        # Using ``ecs.Secret.from_secrets_manager`` (the ``secrets=`` arg, NOT #
        # ``environment=``) means the values are fetched by the ECS agent at   #
        # launch and never rendered into the CloudFormation template or the    #
        # task definition's plaintext env.                                     #
        #                                                                      #
        # The RDS secret has no ready-made URL, so its individual fields are   #
        # injected as DB_USER/DB_PASSWORD/DB_HOST/DB_PORT/DB_NAME and           #
        # ``app/config.py`` composes ``postgresql+psycopg2://...`` from them.   #
        # The field names here MUST match the ones config.py reads.            #
        # ------------------------------------------------------------------ #
        container_secrets: dict[str, ecs.Secret] = {}
        if flask_secret is not None:
            container_secrets["SECRET_KEY"] = ecs.Secret.from_secrets_manager(
                flask_secret, field="SECRET_KEY"
            )
        if openai_secret is not None:
            container_secrets["OPENAI_API_KEY"] = (
                ecs.Secret.from_secrets_manager(
                    openai_secret, field="OPENAI_API_KEY"
                )
            )
        if db_secret is not None:
            # RDS-generated secret fields -> individual DB_* env vars. config.py
            # reads exactly these names to build SQLALCHEMY_DATABASE_URI.
            container_secrets["DB_USER"] = ecs.Secret.from_secrets_manager(
                db_secret, field="username"
            )
            container_secrets["DB_PASSWORD"] = ecs.Secret.from_secrets_manager(
                db_secret, field="password"
            )
            container_secrets["DB_HOST"] = ecs.Secret.from_secrets_manager(
                db_secret, field="host"
            )
            container_secrets["DB_PORT"] = ecs.Secret.from_secrets_manager(
                db_secret, field="port"
            )
            container_secrets["DB_NAME"] = ecs.Secret.from_secrets_manager(
                db_secret, field="dbname"
            )

        # Container image — uses the ECR repository built from the Dockerfile.
        container = self._task_definition.add_container(
            "FlaskApiContainer",
            image=ecs.ContainerImage.from_ecr_repository(
                self._ecr_repo, tag="latest"
            ),
            logging=ecs.LogDrivers.aws_logs(
                stream_prefix="flask-api",
                log_group=log_group,
            ),
            environment={
                # Non-sensitive runtime configuration.
                "FLASK_ENV": "staging",
                "PORT": "5000",
            },
            # Sensitive values resolve from Secrets Manager at task start (see
            # above); none of these ever appears in the template or env file.
            secrets=container_secrets,
            health_check=ecs.HealthCheck(
                command=[
                    "CMD-SHELL",
                    "curl -f http://localhost:5000/health || exit 1",
                ],
                interval=Duration.seconds(30),
                timeout=Duration.seconds(5),
                retries=3,
                start_period=Duration.seconds(60),
            ),
        )

        container.add_port_mappings(
            ecs.PortMapping(
                container_port=5000,
                protocol=ecs.Protocol.TCP,
            )
        )

        # ------------------------------------------------------------------ #
        # Security Groups                                                     #
        # ------------------------------------------------------------------ #
        alb_sg = ec2.SecurityGroup(
            self,
            "AlbSecurityGroup",
            vpc=self._vpc,
            description="Allow HTTP/HTTPS inbound to the ALB",
            allow_all_outbound=True,
        )
        alb_sg.add_ingress_rule(
            peer=ec2.Peer.any_ipv4(),
            connection=ec2.Port.tcp(80),
            description="HTTP from internet",
        )
        alb_sg.add_ingress_rule(
            peer=ec2.Peer.any_ipv4(),
            connection=ec2.Port.tcp(443),
            description="HTTPS from internet",
        )

        service_sg = ec2.SecurityGroup(
            self,
            "ServiceSecurityGroup",
            vpc=self._vpc,
            description="Allow traffic from ALB to Fargate tasks on port 5000",
            allow_all_outbound=True,
        )
        service_sg.add_ingress_rule(
            peer=alb_sg,
            connection=ec2.Port.tcp(5000),
            description="From ALB to Flask container",
        )

        # ------------------------------------------------------------------ #
        # ECS Fargate Service                                                 #
        # ------------------------------------------------------------------ #
        # Desired task count is context-driven: app.py publishes
        # ``apiDesiredCount`` from EnvConfig (1 for staging, 2 for prod) for
        # exactly this purpose. We read it here, with the same documented
        # fallback of 1 that MonitoringStack/OR-6 uses for its
        # ``EcsRunningTasksBelowDesired`` alarm threshold, so the running
        # service and that alarm's LESS_THAN threshold always derive from the
        # same value and agree in every environment. (Previously this was
        # hardcoded to 1, which left the prod alarm, keyed to 2, permanently
        # in ALARM.)
        desired_count: int = self.node.try_get_context("apiDesiredCount") or 1

        self._service = ecs.FargateService(
            self,
            "ApiService",
            cluster=self._cluster,
            task_definition=self._task_definition,
            desired_count=desired_count,
            vpc_subnets=ec2.SubnetSelection(
                subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
            ),
            security_groups=[service_sg],
            # Allow new deployments to temporarily exceed the desired count.
            min_healthy_percent=50,
            max_healthy_percent=200,
            # Enable ECS managed tags and propagate task tags for cost tracking.
            enable_ecs_managed_tags=True,
            propagate_tags=ecs.PropagatedTagSource.SERVICE,
        )

        # ------------------------------------------------------------------ #
        # Auto-scaling — target 70% CPU utilisation                          #
        # ------------------------------------------------------------------ #
        # ``min_capacity`` tracks the desired count so a scale-in can never
        # drop the service below the per-env baseline (e.g. prod stays at 2),
        # keeping it consistent with the ``EcsRunningTasksBelowDesired`` alarm
        # threshold. ``max_capacity`` stays at 4 for burst headroom.
        scalable_target = self._service.auto_scale_task_count(
            min_capacity=desired_count,
            max_capacity=4,
        )

        scalable_target.scale_on_cpu_utilization(
            "CpuScaling",
            target_utilization_percent=70,
            scale_in_cooldown=Duration.seconds(60),
            scale_out_cooldown=Duration.seconds(30),
        )

        # ------------------------------------------------------------------ #
        # Application Load Balancer                                          #
        # ------------------------------------------------------------------ #
        self._alb = elbv2.ApplicationLoadBalancer(
            self,
            "ApiAlb",
            vpc=self._vpc,
            internet_facing=True,
            security_group=alb_sg,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            load_balancer_name=f"{self.stack_name}-alb",
        )

        # HTTP listener — forward to the Fargate service on port 5000.
        http_listener = self._alb.add_listener(
            "HttpListener",
            port=80,
            open=False,  # Security group already permits port 80.
        )

        # Capture the target group to a field so MonitoringStack (OR-6) can
        # alarm on it (unhealthy host count, per-target 5xx, p95 response
        # time). Previously this call's return value was discarded; the target
        # group is otherwise unreachable from sibling stacks.
        self._target_group = http_listener.add_targets(
            "FlaskServiceTarget",
            port=5000,
            protocol=elbv2.ApplicationProtocol.HTTP,
            targets=[self._service],
            health_check=elbv2.HealthCheck(
                path="/health",
                healthy_http_codes="200",
                interval=Duration.seconds(30),
                timeout=Duration.seconds(5),
                healthy_threshold_count=2,
                unhealthy_threshold_count=3,
            ),
            deregistration_delay=Duration.seconds(30),
        )

        # ------------------------------------------------------------------ #
        # OR-9 — API custom domain: zone lookup + regional ACM cert          #
        # ------------------------------------------------------------------ #
        # Apex domain is context-driven (app.py publishes ``domainName``) with
        # a documented fallback so synth logic never crashes when absent. The
        # API is served at ``api.<domainName>``.
        domain_name = self.node.try_get_context("domainName") or "recipemate.me"
        api_domain = f"api.{domain_name}"

        # Reference the EXISTING hosted zone — never create a second zone. This
        # is an AWS context lookup that needs account credentials at synth time.
        zone = route53.HostedZone.from_lookup(
            self, "HostedZone", domain_name=domain_name
        )

        # Regional certificate: API Gateway v2 regional custom domains require
        # the cert in the SAME region as the API (this us-east-2 stack), so we
        # use the standard ``acm.Certificate`` with no ``region=`` override
        # (contrast CloudFront, which needs a us-east-1 cert). DNS validation
        # (records written into ``zone``) gives automatic certificate renewal.
        api_certificate = acm.Certificate(
            self,
            "ApiCertificate",
            domain_name=api_domain,
            validation=acm.CertificateValidation.from_dns(zone),
        )

        # API Gateway v2 custom domain. Attached below as the HTTP API's default
        # domain mapping, which creates the base-path (empty path) API mapping.
        self._api_domain = apigwv2.DomainName(
            self,
            "ApiCustomDomain",
            domain_name=api_domain,
            certificate=api_certificate,
        )

        # ------------------------------------------------------------------ #
        # API Gateway HTTP API → ALB                                         #
        # ------------------------------------------------------------------ #
        alb_integration = apigwv2_integrations.HttpAlbIntegration(
            "AlbIntegration",
            listener=http_listener,
            # Forward all methods and paths to the ALB.
            method=apigwv2.HttpMethod.ANY,
            parameter_mapping=apigwv2.ParameterMapping()
            .overwrite_header(
                "X-Forwarded-Proto",
                apigwv2.MappingValue.custom("https"),
            ),
        )

        self._api = apigwv2.HttpApi(
            self,
            "HttpApi",
            api_name=f"{self.stack_name}-api",
            description="RecipeMate Flask API via ECS Fargate",
            # Proxy all paths and methods to the ALB.
            default_integration=alb_integration,
            # OR-9: serve the API on the custom domain at the base path. This
            # creates the API mapping from api.<domain> to the default stage.
            default_domain_mapping=apigwv2.DomainMappingOptions(
                domain_name=self._api_domain,
            ),
            # CORS is handled by the Flask app; no additional API Gateway CORS
            # configuration needed here.
            cors_preflight=None,
        )

        # ------------------------------------------------------------------ #
        # OR-9 — Route 53 alias record (api.<domain> -> custom domain)       #
        # ------------------------------------------------------------------ #
        route53.ARecord(
            self,
            "ApiAliasRecord",
            zone=zone,
            record_name="api",
            target=route53.RecordTarget.from_alias(
                targets.ApiGatewayv2DomainProperties(
                    regional_domain_name=self._api_domain.regional_domain_name,
                    regional_hosted_zone_id=(
                        self._api_domain.regional_hosted_zone_id
                    ),
                )
            ),
        )

        # ------------------------------------------------------------------ #
        # OR-5 — Default-route throttling on the $default stage               #
        # ------------------------------------------------------------------ #
        # HttpApi auto-creates a ``$default`` stage, and at aws-cdk-lib 2.144.0
        # HttpApiProps offers no throttle knob for it. Set the throttle on the
        # stage's underlying L1 CfnStage via ``default_route_settings`` instead.
        # Burst/rate are context-driven with conservative documented defaults.
        throttle_rate = (
            self.node.try_get_context("apiThrottleRate")
            or DEFAULT_API_THROTTLE_RATE
        )
        throttle_burst = (
            self.node.try_get_context("apiThrottleBurst")
            or DEFAULT_API_THROTTLE_BURST
        )
        cfn_stage: apigwv2.CfnStage = (
            self._api.default_stage.node.default_child
        )
        cfn_stage.default_route_settings = (
            apigwv2.CfnStage.RouteSettingsProperty(
                throttling_burst_limit=int(throttle_burst),
                throttling_rate_limit=float(throttle_rate),
            )
        )

        # ------------------------------------------------------------------ #
        # OR-5 — REGIONAL (us-east-2) WAF WebACL + stage association          #
        # ------------------------------------------------------------------ #
        # A REGIONAL-scoped WebACL protects the regional API Gateway stage. It
        # shares its rule shape (AWS managed common set + IP rate-based rule)
        # with the CLOUDFRONT WebACL via the shared ``_build_waf_rules`` helper.
        waf_rate_limit = int(
            self.node.try_get_context("wafRateLimit") or 2000
        )
        self._api_web_acl = wafv2.CfnWebACL(
            self,
            "ApiWebAcl",
            scope="REGIONAL",
            default_action=wafv2.CfnWebACL.DefaultActionProperty(
                allow=wafv2.CfnWebACL.AllowActionProperty()
            ),
            visibility_config=wafv2.CfnWebACL.VisibilityConfigProperty(
                cloud_watch_metrics_enabled=True,
                sampled_requests_enabled=True,
                metric_name=f"{self.stack_name}-api-webacl",
            ),
            rules=_build_waf_rules(f"{self.stack_name}-api", waf_rate_limit),
        )

        # Associate the WebACL with the HTTP API's $default stage. The resource
        # ARN for an API Gateway v2 HTTP API stage has the shape
        # ``arn:aws:apigateway:<region>::/apis/<apiId>/stages/<stageName>``;
        # build it from this stack's region, the API id, and the stage name.
        stage_name = self._api.default_stage.stage_name
        stage_arn = (
            f"arn:aws:apigateway:{self.region}::/apis/"
            f"{self._api.api_id}/stages/{stage_name}"
        )
        waf_association = wafv2.CfnWebACLAssociation(
            self,
            "ApiWebAclAssociation",
            resource_arn=stage_arn,
            web_acl_arn=self._api_web_acl.attr_arn,
        )
        # The stage must exist before WAF can associate with it; make the
        # ordering explicit (the ARN is a plain string, so no implicit edge).
        waf_association.node.add_dependency(self._api.default_stage)

        # ------------------------------------------------------------------ #
        # CloudFormation Outputs                                              #
        # ------------------------------------------------------------------ #
        cdk.CfnOutput(
            self,
            "ApiWebAclArn",
            value=self._api_web_acl.attr_arn,
            description=(
                "REGIONAL (us-east-2) WAF WebACL ARN associated with the HTTP "
                "API $default stage (OR-5)"
            ),
        )

        cdk.CfnOutput(
            self,
            "EcrRepositoryUri",
            value=self._ecr_repo.repository_uri,
            description="ECR repository URI for the Flask API image",
        )

        cdk.CfnOutput(
            self,
            "EcsClusterName",
            value=self._cluster.cluster_name,
            description="ECS cluster name",
        )

        cdk.CfnOutput(
            self,
            "AlbDnsName",
            value=self._alb.load_balancer_dns_name,
            description="ALB DNS name",
        )

        cdk.CfnOutput(
            self,
            "ApiEndpoint",
            value=self._api.api_endpoint,
            description="API Gateway HTTP API endpoint URL",
        )

        cdk.CfnOutput(
            self,
            "ApiCustomDomainUrl",
            value=f"https://{api_domain}",
            description="API Gateway custom domain URL (OR-9)",
        )

    # ---------------------------------------------------------------------- #
    # Public properties                                                       #
    # ---------------------------------------------------------------------- #

    @property
    def ecr_repo(self) -> ecr.Repository:
        """The ECR repository holding the Flask API Docker image."""
        return self._ecr_repo

    @property
    def cluster(self) -> ecs.Cluster:
        """The ECS Fargate cluster."""
        return self._cluster

    @property
    def service(self) -> ecs.FargateService:
        """The ECS Fargate service running the Flask API."""
        return self._service

    @property
    def api(self) -> apigwv2.HttpApi:
        """The API Gateway HTTP API fronting the Fargate service."""
        return self._api

    @property
    def api_web_acl(self) -> wafv2.CfnWebACL:
        """The REGIONAL (us-east-2) WAF WebACL fronting the HTTP API stage (OR-5)."""
        return self._api_web_acl

    @property
    def alb(self) -> elbv2.ApplicationLoadBalancer:
        """The internet-facing Application Load Balancer in front of the service.

        Exposed so MonitoringStack (OR-6) can build the load-balancer-level
        5xx alarm from ``metric_http_code_elb``.
        """
        return self._alb

    @property
    def target_group(self) -> elbv2.ApplicationTargetGroup:
        """The ALB target group holding the Fargate tasks.

        Exposed so MonitoringStack (OR-6) can alarm on unhealthy host count,
        per-target 5xx responses, and p95 target response time.
        """
        return self._target_group

    @property
    def task_definition(self) -> ecs.FargateTaskDefinition:
        """The Fargate task definition for the Flask API container.

        The CI pipeline reads this definition's family at deploy time, swaps
        the container image to the immutable commit-SHA tag, and registers a
        new revision so each deploy is traceable and rollback-able.
        """
        return self._task_definition

    @property
    def task_role(self) -> iam.Role:
        """The ECS task role (application-level AWS permissions).

        Exposed so the CI pipeline can scope ``iam:PassRole`` to exactly this
        role when it registers a new task-definition revision.
        """
        return self._task_role

    @property
    def execution_role(self) -> iam.Role:
        """The ECS task execution role (ECR pull + CloudWatch logs).

        Exposed so the CI pipeline can scope ``iam:PassRole`` to exactly this
        role when it registers a new task-definition revision.
        """
        return self._execution_role
