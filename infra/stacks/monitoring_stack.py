"""
MonitoringStack: cross-tier CloudWatch alarms, a dedicated alerting SNS topic,
and a summary dashboard for RecipeMate (TASK-8.7).

Container Insights and the individual service constructs already exist in
``ApiStack``, ``DatabaseStack``, ``QueueStack``, and ``CacheStack``; this stack
adds no new application resources. It only reads metrics from, and attaches
alarm actions to, resources exposed as constructor properties by those stacks
(the same cross-stack-reference pattern ``infra/app.py`` already uses for
``db_secret`` / ``openai_secret`` / ``flask_secret``).

Alerting topic
---------------
A new SNS topic (``AlertingTopic``) is created here, distinct from the
existing APNs push-notifications topic referenced by ``QueueStack`` via the
``snsNotificationsTopicArn`` context key. That topic notifies end users of
extraction results; this one notifies operators of infrastructure trouble.
No subscription is created automatically — wiring a real email/Slack endpoint
is an explicit follow-up (see the PR description / verification note), so the
topic ships with zero subscribers until an operator adds one, e.g.::

    aws sns subscribe --topic-arn <AlertingTopicArn> \\
        --protocol email --notification-endpoint ops@recipemate.me

Properties exposed for other stacks:
  - ``alerting_topic`` – the SNS Topic every alarm here notifies.
"""
from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import (
    Duration,
    Stack,
    aws_apigatewayv2 as apigwv2,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_ecs as ecs,
    aws_elasticache as elasticache,
    aws_elasticloadbalancingv2 as elbv2,
    aws_lambda as aws_lambda,
    aws_rds as rds,
    aws_sns as sns,
    aws_sqs as sqs,
)
from constructs import Construct

# Lambda extraction timeout (mirrors QueueStack.LAMBDA_TIMEOUT) — the duration
# alarm fires at 90% of this so operators see trouble before messages are
# redelivered by the queue's visibility timeout.
EXTRACTION_LAMBDA_TIMEOUT_SECONDS = 120
EXTRACTION_DURATION_ALARM_THRESHOLD_MS = int(
    EXTRACTION_LAMBDA_TIMEOUT_SECONDS * 0.9 * 1000
)


class MonitoringStack(Stack):
    """
    Creates:
      - An ``AlertingTopic`` SNS topic (no subscriptions wired yet).
      - CloudWatch alarms for ECS, ALB, API Gateway, RDS, the extraction SQS
        queue/DLQ, the extraction Lambda, and the ElastiCache Redis cluster,
        every one of them notifying ``AlertingTopic`` on ALARM.
      - A ``RecipeMate-Monitoring`` CloudWatch dashboard with one widget row
        per tier.

    Cross-stack references (keyword-only), supplied by ``infra/app.py``:
      - ``ecs_cluster``        – ``ApiStack.cluster``
      - ``ecs_service``        – ``ApiStack.service``
      - ``alb``                – ``ApiStack.alb`` (internet-facing ALB)
      - ``target_group``       – ``ApiStack.target_group`` (unhealthy-host-count
        is a target-group metric, not an ALB-level one)
      - ``http_api``           – ``ApiStack.api`` (API Gateway HTTP API)
      - ``db_instance``        – ``DatabaseStack.instance``
      - ``extraction_queue``   – ``QueueStack.queue``
      - ``extraction_dlq``     – ``QueueStack.dlq``
      - ``extraction_lambda``  – ``QueueStack.extraction_lambda``
      - ``redis_cluster``      – ``CacheStack.redis``
      - ``db_multi_az``        – whether the RDS instance is Multi-AZ (controls
        whether the failover-event alarm is created; prod only)
    """

    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        ecs_cluster: ecs.ICluster,
        ecs_service: ecs.FargateService,
        alb: elbv2.ApplicationLoadBalancer,
        target_group: elbv2.ApplicationTargetGroup,
        http_api: apigwv2.HttpApi,
        db_instance: rds.DatabaseInstance,
        extraction_queue: sqs.Queue,
        extraction_dlq: sqs.Queue,
        extraction_lambda: aws_lambda.Function,
        redis_cluster: elasticache.CfnCacheCluster,
        db_multi_az: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(scope, id, **kwargs)

        # ------------------------------------------------------------------ #
        # Alerting SNS topic — distinct from the APNs notifications topic.   #
        # ------------------------------------------------------------------ #
        self._alerting_topic = sns.Topic(
            self,
            "AlertingTopic",
            topic_name=f"{self.stack_name}-alerts",
            display_name="RecipeMate Infrastructure Alerts",
        )
        alarm_action = cw_actions.SnsAction(self._alerting_topic)

        all_widgets: list[list[cloudwatch.IWidget]] = []

        # ------------------------------------------------------------------ #
        # ECS alarms                                                          #
        # ------------------------------------------------------------------ #
        ecs_cpu_metric = ecs_service.metric_cpu_utilization(
            period=Duration.minutes(5)
        )
        ecs_cpu_alarm = cloudwatch.Alarm(
            self,
            "EcsCpuHighAlarm",
            alarm_name=f"{self.stack_name}-ecs-cpu-high",
            metric=ecs_cpu_metric,
            threshold=85,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        ecs_cpu_alarm.add_alarm_action(alarm_action)

        ecs_memory_metric = ecs_service.metric_memory_utilization(
            period=Duration.minutes(5)
        )
        ecs_memory_alarm = cloudwatch.Alarm(
            self,
            "EcsMemoryHighAlarm",
            alarm_name=f"{self.stack_name}-ecs-memory-high",
            metric=ecs_memory_metric,
            threshold=85,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        ecs_memory_alarm.add_alarm_action(alarm_action)

        # Running task count below desired: desired - running > 0.
        ecs_running_count_metric = cloudwatch.Metric(
            namespace="ECS/ContainerInsights",
            metric_name="RunningTaskCount",
            dimensions_map={
                "ClusterName": ecs_cluster.cluster_name,
                "ServiceName": ecs_service.service_name,
            },
            statistic="Average",
            period=Duration.minutes(5),
        )
        ecs_desired_count_metric = cloudwatch.Metric(
            namespace="ECS/ContainerInsights",
            metric_name="DesiredTaskCount",
            dimensions_map={
                "ClusterName": ecs_cluster.cluster_name,
                "ServiceName": ecs_service.service_name,
            },
            statistic="Average",
            period=Duration.minutes(5),
        )
        ecs_task_deficit_metric = cloudwatch.MathExpression(
            expression="desired - running",
            using_metrics={
                "desired": ecs_desired_count_metric,
                "running": ecs_running_count_metric,
            },
            period=Duration.minutes(5),
            label="RunningTaskDeficit",
        )
        ecs_task_count_alarm = cloudwatch.Alarm(
            self,
            "EcsRunningTaskCountLowAlarm",
            alarm_name=f"{self.stack_name}-ecs-running-tasks-below-desired",
            metric=ecs_task_deficit_metric,
            threshold=0,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        )
        ecs_task_count_alarm.add_alarm_action(alarm_action)

        all_widgets.append(
            [
                cloudwatch.GraphWidget(
                    title="ECS CPU / Memory Utilization",
                    left=[ecs_cpu_metric, ecs_memory_metric],
                    width=12,
                ),
                cloudwatch.GraphWidget(
                    title="ECS Running vs Desired Task Count",
                    left=[ecs_running_count_metric, ecs_desired_count_metric],
                    width=12,
                ),
            ]
        )

        # ------------------------------------------------------------------ #
        # ALB alarms                                                          #
        # ------------------------------------------------------------------ #
        alb_5xx_metric = alb.metrics.http_code_elb(
            elbv2.HttpCodeElb.ELB_5XX_COUNT, period=Duration.minutes(5)
        )
        alb_5xx_alarm = cloudwatch.Alarm(
            self,
            "AlbHigh5xxAlarm",
            alarm_name=f"{self.stack_name}-alb-5xx-rate",
            metric=alb_5xx_metric,
            threshold=10,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        alb_5xx_alarm.add_alarm_action(alarm_action)

        # ApplicationTargetGroup's typed metrics proxy exposes healthy_host_count
        # but not an unhealthy counterpart (that one only exists on Network LB
        # target groups) — build it via custom() against the same namespace.
        alb_unhealthy_hosts_metric = target_group.metrics.custom(
            "UnHealthyHostCount",
            period=Duration.minutes(1),
            statistic="Maximum",
        )
        alb_unhealthy_alarm = cloudwatch.Alarm(
            self,
            "AlbUnhealthyHostCountAlarm",
            alarm_name=f"{self.stack_name}-alb-unhealthy-hosts",
            metric=alb_unhealthy_hosts_metric,
            threshold=0,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        alb_unhealthy_alarm.add_alarm_action(alarm_action)

        alb_p95_latency_metric = alb.metrics.target_response_time(
            statistic="p95", period=Duration.minutes(5)
        )
        alb_p95_latency_alarm = cloudwatch.Alarm(
            self,
            "AlbP95TargetResponseTimeAlarm",
            alarm_name=f"{self.stack_name}-alb-p95-target-response-time",
            metric=alb_p95_latency_metric,
            threshold=2,  # seconds
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        alb_p95_latency_alarm.add_alarm_action(alarm_action)

        all_widgets.append(
            [
                cloudwatch.GraphWidget(
                    title="ALB 5xx Count / Unhealthy Hosts",
                    left=[alb_5xx_metric],
                    right=[alb_unhealthy_hosts_metric],
                    width=12,
                ),
                cloudwatch.GraphWidget(
                    title="ALB Target Response Time (p95)",
                    left=[alb_p95_latency_metric],
                    width=12,
                ),
            ]
        )

        # ------------------------------------------------------------------ #
        # API Gateway (HTTP API) alarms                                      #
        # ------------------------------------------------------------------ #
        apigw_dimensions = {"ApiId": http_api.api_id}
        apigw_5xx_metric = cloudwatch.Metric(
            namespace="AWS/ApiGateway",
            metric_name="5xx",
            dimensions_map=apigw_dimensions,
            statistic="Sum",
            period=Duration.minutes(5),
        )
        apigw_5xx_alarm = cloudwatch.Alarm(
            self,
            "ApiGateway5xxAlarm",
            alarm_name=f"{self.stack_name}-apigw-5xx",
            metric=apigw_5xx_metric,
            threshold=10,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        apigw_5xx_alarm.add_alarm_action(alarm_action)

        apigw_p99_latency_metric = cloudwatch.Metric(
            namespace="AWS/ApiGateway",
            metric_name="Latency",
            dimensions_map=apigw_dimensions,
            statistic="p99",
            period=Duration.minutes(5),
        )
        apigw_p99_latency_alarm = cloudwatch.Alarm(
            self,
            "ApiGatewayP99LatencyAlarm",
            alarm_name=f"{self.stack_name}-apigw-p99-latency",
            metric=apigw_p99_latency_metric,
            threshold=2000,  # ms
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        apigw_p99_latency_alarm.add_alarm_action(alarm_action)

        apigw_throttle_metric = cloudwatch.Metric(
            namespace="AWS/ApiGateway",
            metric_name="ThrottleCount",
            dimensions_map=apigw_dimensions,
            statistic="Sum",
            period=Duration.minutes(5),
        )
        apigw_throttle_alarm = cloudwatch.Alarm(
            self,
            "ApiGatewayThrottleCountAlarm",
            alarm_name=f"{self.stack_name}-apigw-throttle-count",
            metric=apigw_throttle_metric,
            threshold=20,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        apigw_throttle_alarm.add_alarm_action(alarm_action)

        all_widgets.append(
            [
                cloudwatch.GraphWidget(
                    title="API Gateway 5xx / Throttles",
                    left=[apigw_5xx_metric, apigw_throttle_metric],
                    width=12,
                ),
                cloudwatch.GraphWidget(
                    title="API Gateway Latency (p99)",
                    left=[apigw_p99_latency_metric],
                    width=12,
                ),
            ]
        )

        # ------------------------------------------------------------------ #
        # RDS alarms                                                          #
        # ------------------------------------------------------------------ #
        rds_cpu_metric = db_instance.metric_cpu_utilization(
            period=Duration.minutes(5)
        )
        rds_cpu_alarm = cloudwatch.Alarm(
            self,
            "RdsCpuHighAlarm",
            alarm_name=f"{self.stack_name}-rds-cpu-high",
            metric=rds_cpu_metric,
            threshold=85,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        rds_cpu_alarm.add_alarm_action(alarm_action)

        rds_free_storage_metric = db_instance.metric_free_storage_space(
            period=Duration.minutes(5)
        )
        rds_free_storage_alarm = cloudwatch.Alarm(
            self,
            "RdsFreeStorageLowAlarm",
            alarm_name=f"{self.stack_name}-rds-free-storage-low",
            metric=rds_free_storage_metric,
            # allocated_storage is 20 GiB (DatabaseStack); alert below 2 GiB free.
            threshold=2 * 1024 * 1024 * 1024,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        rds_free_storage_alarm.add_alarm_action(alarm_action)

        rds_connections_metric = db_instance.metric_database_connections(
            period=Duration.minutes(5)
        )
        rds_connections_alarm = cloudwatch.Alarm(
            self,
            "RdsConnectionsHighAlarm",
            alarm_name=f"{self.stack_name}-rds-connections-high",
            metric=rds_connections_metric,
            # db.t4g.micro's default max_connections is in the low hundreds;
            # alert well before exhaustion.
            threshold=80,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        rds_connections_alarm.add_alarm_action(alarm_action)

        rds_widgets: list[cloudwatch.IWidget] = [
            cloudwatch.GraphWidget(
                title="RDS CPU / Connections",
                left=[rds_cpu_metric],
                right=[rds_connections_metric],
                width=12,
            ),
            cloudwatch.GraphWidget(
                title="RDS Free Storage Space",
                left=[rds_free_storage_metric],
                width=12,
            ),
        ]

        # Failover event alarm — only meaningful for a Multi-AZ instance
        # (prod). ``db_multi_az`` is passed explicitly rather than read off
        # the instance, since the CDK token for a boolean prop isn't
        # introspectable post-construction.
        if db_multi_az:
            rds_failover_metric = cloudwatch.Metric(
                namespace="AWS/RDS",
                metric_name="FailoverEvent",
                dimensions_map={
                    "DBInstanceIdentifier": db_instance.instance_identifier
                },
                statistic="Sum",
                period=Duration.minutes(5),
            )
            rds_failover_alarm = cloudwatch.Alarm(
                self,
                "RdsFailoverEventAlarm",
                alarm_name=f"{self.stack_name}-rds-failover-event",
                metric=rds_failover_metric,
                threshold=0,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            rds_failover_alarm.add_alarm_action(alarm_action)
            rds_widgets.append(
                cloudwatch.GraphWidget(
                    title="RDS Failover Events (Multi-AZ)",
                    left=[rds_failover_metric],
                    width=12,
                )
            )

        all_widgets.append(rds_widgets)

        # ------------------------------------------------------------------ #
        # SQS extraction queue alarms                                        #
        # ------------------------------------------------------------------ #
        dlq_depth_metric = extraction_dlq.metric_approximate_number_of_messages_visible(
            period=Duration.minutes(5)
        )
        dlq_depth_alarm = cloudwatch.Alarm(
            self,
            "ExtractionDlqDepthAlarm",
            alarm_name=f"{self.stack_name}-extraction-dlq-depth",
            metric=dlq_depth_metric,
            threshold=0,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        dlq_depth_alarm.add_alarm_action(alarm_action)

        oldest_message_age_metric = (
            extraction_queue.metric_approximate_age_of_oldest_message(
                period=Duration.minutes(5)
            )
        )
        oldest_message_age_alarm = cloudwatch.Alarm(
            self,
            "ExtractionQueueOldestMessageAgeAlarm",
            alarm_name=f"{self.stack_name}-extraction-queue-oldest-message-age",
            metric=oldest_message_age_metric,
            # The visibility timeout is 300s; an oldest-message age well past
            # that means messages are stuck, not just mid-processing.
            threshold=600,  # seconds
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        oldest_message_age_alarm.add_alarm_action(alarm_action)

        all_widgets.append(
            [
                cloudwatch.GraphWidget(
                    title="Extraction DLQ Depth",
                    left=[dlq_depth_metric],
                    width=12,
                ),
                cloudwatch.GraphWidget(
                    title="Extraction Queue — Oldest Message Age",
                    left=[oldest_message_age_metric],
                    width=12,
                ),
            ]
        )

        # ------------------------------------------------------------------ #
        # Lambda extraction alarms                                           #
        # ------------------------------------------------------------------ #
        lambda_errors_metric = extraction_lambda.metric_errors(
            period=Duration.minutes(5), statistic="Sum"
        )
        lambda_invocations_metric = extraction_lambda.metric_invocations(
            period=Duration.minutes(5), statistic="Sum"
        )
        lambda_error_rate_metric = cloudwatch.MathExpression(
            expression="(errors / MAX([invocations, 1])) * 100",
            using_metrics={
                "errors": lambda_errors_metric,
                "invocations": lambda_invocations_metric,
            },
            period=Duration.minutes(5),
            label="ExtractionLambdaErrorRatePercent",
        )
        lambda_error_rate_alarm = cloudwatch.Alarm(
            self,
            "ExtractionLambdaErrorRateAlarm",
            alarm_name=f"{self.stack_name}-extraction-lambda-error-rate",
            metric=lambda_error_rate_metric,
            threshold=10,  # percent
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        lambda_error_rate_alarm.add_alarm_action(alarm_action)

        lambda_throttles_metric = extraction_lambda.metric_throttles(
            period=Duration.minutes(5), statistic="Sum"
        )
        lambda_throttles_alarm = cloudwatch.Alarm(
            self,
            "ExtractionLambdaThrottlesAlarm",
            alarm_name=f"{self.stack_name}-extraction-lambda-throttles",
            metric=lambda_throttles_metric,
            threshold=0,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        lambda_throttles_alarm.add_alarm_action(alarm_action)

        lambda_duration_metric = extraction_lambda.metric_duration(
            period=Duration.minutes(5), statistic="p99"
        )
        lambda_duration_alarm = cloudwatch.Alarm(
            self,
            "ExtractionLambdaDurationNearTimeoutAlarm",
            alarm_name=f"{self.stack_name}-extraction-lambda-duration-near-timeout",
            metric=lambda_duration_metric,
            # 90% of the 120s timeout, in milliseconds.
            threshold=EXTRACTION_DURATION_ALARM_THRESHOLD_MS,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        lambda_duration_alarm.add_alarm_action(alarm_action)

        all_widgets.append(
            [
                cloudwatch.GraphWidget(
                    title="Extraction Lambda Errors / Throttles",
                    left=[lambda_errors_metric, lambda_throttles_metric],
                    width=12,
                ),
                cloudwatch.GraphWidget(
                    title="Extraction Lambda Duration (p99, ms)",
                    left=[lambda_duration_metric],
                    width=12,
                ),
            ]
        )

        # ------------------------------------------------------------------ #
        # ElastiCache Redis alarms                                           #
        # ------------------------------------------------------------------ #
        # CfnCacheCluster doesn't expose metric_* helpers (unlike the L2
        # constructs above), so these are built directly against the
        # AWS/ElastiCache namespace with the CacheClusterId dimension.
        redis_dimensions = {"CacheClusterId": redis_cluster.ref}

        redis_evictions_metric = cloudwatch.Metric(
            namespace="AWS/ElastiCache",
            metric_name="Evictions",
            dimensions_map=redis_dimensions,
            statistic="Sum",
            period=Duration.minutes(5),
        )
        redis_evictions_alarm = cloudwatch.Alarm(
            self,
            "RedisEvictionsAlarm",
            alarm_name=f"{self.stack_name}-redis-evictions",
            metric=redis_evictions_metric,
            threshold=0,
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        redis_evictions_alarm.add_alarm_action(alarm_action)

        redis_memory_metric = cloudwatch.Metric(
            namespace="AWS/ElastiCache",
            metric_name="DatabaseMemoryUsagePercentage",
            dimensions_map=redis_dimensions,
            statistic="Average",
            period=Duration.minutes(5),
        )
        redis_memory_alarm = cloudwatch.Alarm(
            self,
            "RedisMemoryHighAlarm",
            alarm_name=f"{self.stack_name}-redis-memory-high",
            metric=redis_memory_metric,
            threshold=80,  # percent
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        redis_memory_alarm.add_alarm_action(alarm_action)

        redis_cpu_metric = cloudwatch.Metric(
            namespace="AWS/ElastiCache",
            metric_name="EngineCPUUtilization",
            dimensions_map=redis_dimensions,
            statistic="Average",
            period=Duration.minutes(5),
        )
        redis_cpu_alarm = cloudwatch.Alarm(
            self,
            "RedisCpuHighAlarm",
            alarm_name=f"{self.stack_name}-redis-cpu-high",
            metric=redis_cpu_metric,
            threshold=85,  # percent
            evaluation_periods=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        redis_cpu_alarm.add_alarm_action(alarm_action)

        all_widgets.append(
            [
                cloudwatch.GraphWidget(
                    title="Redis CPU / Memory Usage",
                    left=[redis_cpu_metric, redis_memory_metric],
                    width=12,
                ),
                cloudwatch.GraphWidget(
                    title="Redis Evictions",
                    left=[redis_evictions_metric],
                    width=12,
                ),
            ]
        )

        # ------------------------------------------------------------------ #
        # CloudWatch Dashboard — one widget row per tier, in the order the  #
        # widgets were assembled above (ECS, ALB, API Gateway, RDS, SQS,    #
        # Lambda, Redis).                                                   #
        # ------------------------------------------------------------------ #
        self._dashboard = cloudwatch.Dashboard(
            self,
            "MonitoringDashboard",
            dashboard_name=f"{self.stack_name}-overview",
        )
        for row in all_widgets:
            self._dashboard.add_widgets(*row)

        # ------------------------------------------------------------------ #
        # CloudFormation Outputs                                             #
        # ------------------------------------------------------------------ #
        cdk.CfnOutput(
            self,
            "AlertingTopicArn",
            value=self._alerting_topic.topic_arn,
            description=(
                "ARN of the operator alerting SNS topic. No subscription is "
                "configured yet — subscribe an email/Slack endpoint post-deploy."
            ),
        )
        cdk.CfnOutput(
            self,
            "MonitoringDashboardName",
            value=self._dashboard.dashboard_name,
            description="Name of the CloudWatch summary dashboard",
        )

    # ---------------------------------------------------------------------- #
    # Public properties                                                       #
    # ---------------------------------------------------------------------- #

    @property
    def alerting_topic(self) -> sns.Topic:
        """The SNS topic every alarm in this stack notifies on ALARM."""
        return self._alerting_topic
