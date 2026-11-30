"""
QueueStack: the asynchronous recipe-extraction pipeline.

An SQS queue receives extraction jobs enqueued by the API.  A Python Lambda
function consumes the queue (batch size 1), downloads the uploaded image from
S3, calls the GPT-4o vision API, and writes the structured result back to the
database.  Messages that fail repeatedly are routed to a dead-letter queue so
a single poison message never blocks the pipeline.
"""
from __future__ import annotations

import os

import aws_cdk as cdk
from aws_cdk import (
    Duration,
    Stack,
    aws_iam as iam,
    aws_lambda as aws_lambda,
    aws_lambda_event_sources as lambda_event_sources,
    aws_s3 as s3,
    aws_secretsmanager as secretsmanager,
    aws_sns as sns,
    aws_sqs as sqs,
)
from constructs import Construct

# Lambda timeout — the queue's visibility timeout must exceed this so an
# in-flight message is not redelivered while the function is still running.
LAMBDA_TIMEOUT = Duration.seconds(120)
QUEUE_VISIBILITY_TIMEOUT = Duration.seconds(300)

# DLQ-consumer Lambda — it only touches the DB and (optionally) SNS, so it is
# far lighter than the extraction function. A short timeout and modest memory
# are plenty for a status UPDATE plus a best-effort publish.
DLQ_LAMBDA_TIMEOUT = Duration.seconds(60)
DLQ_LAMBDA_MEMORY = 512


class QueueStack(Stack):
    """
    Creates:
      - A dead-letter queue retaining failed extraction messages for 14 days.
      - A main extraction queue with a 300s visibility timeout and a redrive
        policy that sends a message to the DLQ after 3 failed receives.
      - A Python 3.11 Lambda function (``extract_handler.handler``) built from
        the ``lambda/`` asset directory, with a 120s timeout and 1024 MB of
        memory, wired to the queue via an SQS event source (batch size 1).
      - IAM grants allowing the Lambda to consume the queue, read from the
        recipe-images S3 bucket, and fetch the OpenAI API key secret.
      - A Python 3.11 Lambda function (``dlq_handler.handler``) consuming the
        DLQ (batch size 10): it records the permanent failure, defensively
        marks the recipe ``failed`` in the DB, and best-effort notifies the
        user via SNS. Granted consume permission on the DLQ.
      - An SNS topic (``notifications_topic``) that the extraction Lambda's
        existing best-effort ``_publish_notification`` call publishes
        completion events to (TASK-5.1 / TASK-8.10).
      - (Conditional) an SNS **APNs platform application**
        (``apns_platform_application``), created only when Apple push
        credentials are supplied via CDK context — see the "APNs platform
        application" section below. Without those credentials the stack still
        synthesises cleanly (local/CI), matching how ``AuthStack`` makes Sign
        in with Apple conditional on Apple context values.

    Properties exposed for other stacks:
      - ``queue``             – the main extraction SQS Queue.
      - ``dlq``               – the dead-letter SQS Queue.
      - ``extraction_lambda`` – the extraction Lambda Function.
      - ``dlq_lambda``        – the DLQ-consumer Lambda Function.
      - ``notifications_topic``        – the SNS Topic extraction completion
        is published to.
      - ``apns_platform_application``  – the SNS APNs platform application
        (a ``CfnResource`` for ``AWS::SNS::PlatformApplication``) when Apple
        credentials were supplied via context, else ``None``.
    """

    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        openai_secret: secretsmanager.ISecret | None = None,
        env_name: str = "staging",
        **kwargs,
    ) -> None:
        super().__init__(scope, id, **kwargs)

        # ------------------------------------------------------------------ #
        # Resolve references to resources owned by sibling stacks.           #
        #                                                                    #
        # These are supplied via CDK context (``-c key=value``) or fall back #
        # to conventional names so the stack synthesises standalone.         #
        # ------------------------------------------------------------------ #
        s3_bucket_name: str = (
            self.node.try_get_context("imagesBucketName")
            or f"{self.stack_name.lower()}-recipe-images"
        )
        database_url: str = (
            self.node.try_get_context("databaseUrl")
            or "postgresql://localhost:5432/recipemate"
        )

        images_bucket = s3.Bucket.from_bucket_name(
            self, "RecipeImagesBucket", s3_bucket_name
        )

        # Prefer the OpenAI secret handed in by SecretsStack. Falling back to a
        # by-name lookup keeps the stack synthesisable standalone (e.g. in CI).
        openai_secret_name: str = (
            openai_secret.secret_name
            if openai_secret is not None
            else (
                self.node.try_get_context("openaiSecretName")
                or f"recipemate/{env_name}/openai-api-key"
            )
        )
        if openai_secret is None:
            openai_secret = secretsmanager.Secret.from_secret_name_v2(
                self, "OpenAiApiKeySecret", openai_secret_name
            )
        self._openai_secret = openai_secret

        # ------------------------------------------------------------------ #
        # Dead-letter queue — holds messages that fail extraction 3 times.   #
        # ------------------------------------------------------------------ #
        self._dlq = sqs.Queue(
            self,
            "ExtractionDLQ",
            queue_name=f"{self.stack_name}-extraction-dlq",
            # Keep failed messages around long enough to inspect / replay.
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
        )

        # ------------------------------------------------------------------ #
        # Main extraction queue — redrives to the DLQ after 3 receives.      #
        # ------------------------------------------------------------------ #
        self._queue = sqs.Queue(
            self,
            "ExtractionQueue",
            queue_name=f"{self.stack_name}-extraction-queue",
            # Must exceed the Lambda timeout so a message is not redelivered
            # while the function is still processing it.
            visibility_timeout=QUEUE_VISIBILITY_TIMEOUT,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            dead_letter_queue=sqs.DeadLetterQueue(
                max_receive_count=3,
                queue=self._dlq,
            ),
        )

        # The ``lambda/`` directory lives at the repository root. Resolve it to
        # an absolute path relative to this file (infra/stacks/ -> repo root) so
        # the asset is found regardless of the directory cdk is invoked from.
        # Both the extraction function and the DLQ consumer ship from this one
        # asset (``dlq_handler`` imports helpers from ``extract_handler``).
        lambda_asset_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            "lambda",
        )

        # ------------------------------------------------------------------ #
        # Notifications topic — extraction-complete fan-out (TASK-5.1 /      #
        # TASK-8.10).                                                        #
        #                                                                    #
        # The extraction Lambda's existing ``_publish_notification`` publish #
        # (see ``lambda/extract_handler.py``) targets this topic via the     #
        # ``SNS_NOTIFICATIONS_TOPIC_ARN`` environment variable below. This   #
        # topic is intentionally separate from any future alerting/ops SNS  #
        # topic (TASK-8.7) — this one carries end-user push payloads, not    #
        # operational alarms.                                                #
        # ------------------------------------------------------------------ #
        self._notifications_topic = sns.Topic(
            self,
            "NotificationsTopic",
            topic_name=f"{self.stack_name}-notifications",
            display_name="RecipeMate extraction notifications",
        )

        # ------------------------------------------------------------------ #
        # APNs platform application (conditional).                           #
        #                                                                    #
        # An SNS "platform application" is the resource that turns a raw     #
        # APNs device token (stored by ``POST /devices``, see               #
        # ``app/routes/devices.py``) into something SNS can push through —   #
        # each registered token becomes a *platform endpoint* under this     #
        # application, and the notifications topic above can then subscribe #
        # those endpoints. Creating it requires a real Apple Push            #
        # Notification service credential (either the legacy TLS            #
        # certificate+key pair, or a token-based ``.p8`` signing key), which #
        # cannot be registered by this task (no production Apple developer  #
        # account credentials are available here — see                      #
        # ``.kiro/specs/recipemate/tasks.md`` TASK-8.10).                    #
        #                                                                    #
        # The credential is therefore read from CDK context as a Secrets     #
        # Manager / SSM **ARN reference**, never as a literal value:         #
        #                                                                    #
        #   cdk deploy -c apnsCertificateSecretArn=<secrets-manager-arn> \   #
        #              -c apnsPrivateKeySecretArn=<secrets-manager-arn>      #
        #                                                                    #
        # Without both context values the platform application is skipped   #
        # entirely so the stack still synthesises cleanly in local/CI,       #
        # mirroring how ``AuthStack`` makes Sign in with Apple conditional   #
        # on its own Apple context values.                                  #
        # ------------------------------------------------------------------ #
        apns_certificate_secret_arn: str | None = self.node.try_get_context(
            "apnsCertificateSecretArn"
        )
        apns_private_key_secret_arn: str | None = self.node.try_get_context(
            "apnsPrivateKeySecretArn"
        )
        # Sandbox vs. production APNs environment — defaults to the sandbox
        # endpoint so a non-prod deploy that does supply credentials never
        # accidentally talks to production APNs.
        apns_use_sandbox: bool = (
            str(self.node.try_get_context("apnsUseSandbox") or "true").lower()
            != "false"
        )

        self._apns_platform_application: cdk.CfnResource | None = None
        if apns_certificate_secret_arn and apns_private_key_secret_arn:
            apns_certificate_secret = secretsmanager.Secret.from_secret_complete_arn(
                self, "ApnsCertificateSecret", apns_certificate_secret_arn
            )
            apns_private_key_secret = secretsmanager.Secret.from_secret_complete_arn(
                self, "ApnsPrivateKeySecret", apns_private_key_secret_arn
            )

            platform = (
                "APNS_SANDBOX" if apns_use_sandbox else "APNS"
            )
            # ``AWS::SNS::PlatformApplication`` has no typed L1 construct in
            # this version of the CDK SNS module (``aws_cdk.aws_sns`` exposes
            # only Topic/Subscription Cfn* classes) — SNS mobile-push
            # resources are reached via the generic ``CfnResource`` escape
            # hatch instead, specifying the CloudFormation type and
            # properties directly.
            #
            # The certificate/key are taken as literal properties, not a
            # Secrets Manager reference — SNS has no native "fetch credential
            # from Secrets Manager" integration for this resource type. Using
            # CloudFormation dynamic references
            # (``{{resolve:secretsmanager:...}}``) keeps the real PEM/.p8
            # content out of the synthesised template body and CDK context,
            # resolving it only when CloudFormation creates/updates the
            # resource, which is as close as this resource type gets to the
            # "never hardcode credentials" rule the rest of the stack follows.
            self._apns_platform_application = cdk.CfnResource(
                self,
                "ApnsPlatformApplication",
                type="AWS::SNS::PlatformApplication",
                properties={
                    "Name": f"{self.stack_name}-apns",
                    "Platform": platform,
                    "Attributes": {
                        "PlatformCredential": apns_private_key_secret.secret_value.unsafe_unwrap(),
                        "PlatformPrincipal": apns_certificate_secret.secret_value.unsafe_unwrap(),
                    },
                },
            )

        # ------------------------------------------------------------------ #
        # Extraction Lambda function.                                        #
        # ------------------------------------------------------------------ #
        self._extraction_lambda = aws_lambda.Function(
            self,
            "ExtractionFunction",
            function_name=f"{self.stack_name}-extraction",
            runtime=aws_lambda.Runtime.PYTHON_3_11,
            handler="extract_handler.handler",
            code=aws_lambda.Code.from_asset(lambda_asset_dir),
            timeout=LAMBDA_TIMEOUT,
            memory_size=1024,
            environment={
                # Pass the *name* of the secret, not its value. The handler
                # fetches the key from Secrets Manager at runtime via boto3, so
                # the plaintext key never lands in the CloudFormation template
                # or the function's configured environment.
                "OPENAI_SECRET_NAME": openai_secret_name,
                "OPENAI_SECRET_JSON_KEY": "OPENAI_API_KEY",
                "S3_BUCKET": s3_bucket_name,
                "DATABASE_URL": database_url,
                # Completion notifications fan out through this topic; see
                # ``_publish_notification`` in ``lambda/extract_handler.py``.
                "SNS_NOTIFICATIONS_TOPIC_ARN": self._notifications_topic.topic_arn,
            },
            description="Consumes SQS extraction jobs and calls GPT-4o vision",
        )

        # ------------------------------------------------------------------ #
        # Permissions.                                                       #
        # ------------------------------------------------------------------ #
        # Consume messages from the main queue (also wired via the event
        # source below; granting explicitly keeps intent clear).
        self._queue.grant_consume_messages(self._extraction_lambda)

        # Read uploaded images from the recipe-images bucket.
        images_bucket.grant_read(self._extraction_lambda)

        # Fetch the OpenAI API key from Secrets Manager.
        openai_secret.grant_read(self._extraction_lambda)

        # Publish extraction-complete notifications to the notifications topic.
        self._notifications_topic.grant_publish(self._extraction_lambda)

        # Belt-and-braces: allow reading any Secrets Manager secret the
        # function may need (scoped to GetSecretValue).
        self._extraction_lambda.add_to_role_policy(
            iam.PolicyStatement(
                actions=["secretsmanager:GetSecretValue"],
                resources=[openai_secret.secret_arn],
            )
        )

        # ------------------------------------------------------------------ #
        # SQS event source — deliver one message per invocation.            #
        # ------------------------------------------------------------------ #
        self._extraction_lambda.add_event_source(
            lambda_event_sources.SqsEventSource(
                self._queue,
                batch_size=1,
            )
        )

        # ------------------------------------------------------------------ #
        # DLQ-consumer Lambda function.                                       #
        #                                                                     #
        # A message that exhausts the main queue's retries lands in the DLQ.  #
        # This function consumes the DLQ, defensively marks the recipe        #
        # ``failed`` in the DB, logs the dead-letter prominently (so an alarm #
        # can fire on it), and best-effort notifies the user via SNS. It is   #
        # deliberately light — no S3, no OpenAI — so it only receives         #
        # DATABASE_URL and the SNS topic ARN.                                 #
        # ------------------------------------------------------------------ #
        dlq_environment: dict[str, str] = {
            "DATABASE_URL": database_url,
            "SNS_NOTIFICATIONS_TOPIC_ARN": self._notifications_topic.topic_arn,
        }

        self._dlq_lambda = aws_lambda.Function(
            self,
            "DLQConsumerFunction",
            function_name=f"{self.stack_name}-extraction-dlq-consumer",
            runtime=aws_lambda.Runtime.PYTHON_3_11,
            handler="dlq_handler.handler",
            # Same asset as the extraction function — dlq_handler reuses
            # extract_handler's engine / notification helpers.
            code=aws_lambda.Code.from_asset(lambda_asset_dir),
            timeout=DLQ_LAMBDA_TIMEOUT,
            memory_size=DLQ_LAMBDA_MEMORY,
            environment=dlq_environment,
            description=(
                "Consumes dead-lettered extraction jobs: records the "
                "permanent failure and marks the recipe failed"
            ),
        )

        # Consume messages from the dead-letter queue.
        self._dlq.grant_consume_messages(self._dlq_lambda)

        # Best-effort failure notification to the notifications topic.
        self._notifications_topic.grant_publish(self._dlq_lambda)

        # Deliver dead-lettered messages to the consumer. A small batch keeps
        # one slow DB write from stalling the rest; failures are handled per
        # record inside the handler (it never raises) so partial-batch
        # reporting is unnecessary.
        self._dlq_lambda.add_event_source(
            lambda_event_sources.SqsEventSource(
                self._dlq,
                batch_size=10,
            )
        )

        # ------------------------------------------------------------------ #
        # CloudFormation Outputs                                             #
        # ------------------------------------------------------------------ #
        cdk.CfnOutput(
            self,
            "ExtractionQueueUrl",
            value=self._queue.queue_url,
            description="URL of the main extraction SQS queue",
        )
        cdk.CfnOutput(
            self,
            "ExtractionQueueArn",
            value=self._queue.queue_arn,
            description="ARN of the main extraction SQS queue",
        )
        cdk.CfnOutput(
            self,
            "ExtractionDLQUrl",
            value=self._dlq.queue_url,
            description="URL of the extraction dead-letter queue",
        )
        cdk.CfnOutput(
            self,
            "ExtractionLambdaArn",
            value=self._extraction_lambda.function_arn,
            description="ARN of the recipe-extraction Lambda function",
        )
        cdk.CfnOutput(
            self,
            "ExtractionDLQConsumerLambdaArn",
            value=self._dlq_lambda.function_arn,
            description="ARN of the extraction DLQ-consumer Lambda function",
        )
        cdk.CfnOutput(
            self,
            "NotificationsTopicArn",
            value=self._notifications_topic.topic_arn,
            description="ARN of the SNS topic extraction completion is published to",
        )
        if self._apns_platform_application is not None:
            cdk.CfnOutput(
                self,
                "ApnsPlatformApplicationArn",
                value=self._apns_platform_application.ref,
                description=(
                    "ARN of the SNS APNs platform application "
                    "(device tokens become endpoints under this)"
                ),
            )

    # ---------------------------------------------------------------------- #
    # Public properties                                                       #
    # ---------------------------------------------------------------------- #

    @property
    def queue(self) -> sqs.Queue:
        """The main SQS queue carrying extraction jobs."""
        return self._queue

    @property
    def dlq(self) -> sqs.Queue:
        """The dead-letter queue holding messages that failed extraction."""
        return self._dlq

    @property
    def extraction_lambda(self) -> aws_lambda.Function:
        """The Lambda function that consumes the queue and runs extraction."""
        return self._extraction_lambda

    @property
    def dlq_lambda(self) -> aws_lambda.Function:
        """The Lambda function that consumes the dead-letter queue."""
        return self._dlq_lambda

    @property
    def notifications_topic(self) -> sns.Topic:
        """The SNS topic extraction-complete events are published to."""
        return self._notifications_topic

    @property
    def apns_platform_application(self) -> cdk.CfnResource | None:
        """The SNS APNs platform application, or ``None`` if Apple push
        credentials were not supplied via CDK context."""
        return self._apns_platform_application

    @property
    def openai_secret(self):
        """The Secrets Manager secret holding the OpenAI API key."""
        return self._openai_secret
