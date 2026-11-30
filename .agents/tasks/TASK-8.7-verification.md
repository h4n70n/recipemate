# TASK-8.7 — CloudWatch alarms and alerting: verification note

## What was built

`infra/stacks/monitoring_stack.py` — a new `MonitoringStack` that:

- Creates `AlertingTopic` (SNS), named `<stack>-alerts`, distinct from the
  APNs/notifications topic path referenced by `QueueStack` via the
  `snsNotificationsTopicArn` context key. **No subscription is configured** —
  this is a manual follow-up (see PR description).
- Adds alarms, every one wired to `AlertingTopic` via `cw_actions.SnsAction`:
  - **ECS** — CPU > 85% (3x5min), memory > 85% (3x5min), running task count
    below desired (via a `MathExpression` of `DesiredTaskCount - RunningTaskCount`).
  - **ALB** — 5xx count > 10/5min, unhealthy host count > 0 (via the target
    group's `UnHealthyHostCount` metric — this is a target-group metric, not
    an ALB-level one, so `ApiStack` now also exposes `target_group`), p95
    target response time > 2s.
  - **API Gateway (HTTP API)** — 5xx > 10/5min, p99 latency > 2000ms,
    throttle count > 20/5min.
  - **RDS** — CPU > 85%, free storage < 2 GiB, connections > 80; failover
    event alarm created only when `db_multi_az=True` (prod).
  - **SQS extraction** — DLQ depth > 0 (1 period), oldest-message age > 600s
    (visibility timeout is 300s, so this means a message is stuck, not just
    mid-processing).
  - **Lambda extraction** — error rate > 10% (via a `MathExpression` over
    Errors/Invocations), throttles > 0, p99 duration > 108000ms (90% of the
    120s timeout).
  - **Redis** — evictions > 0, memory usage > 80%, CPU > 85%. `CfnCacheCluster`
    has no typed metric helpers, so these are built directly against
    `AWS/ElastiCache` with the `CacheClusterId` dimension.
- Adds a `RecipeMate-<env>-Monitoring-overview` dashboard with one widget
  row per tier (7 rows, 14 widgets), built directly from the same metric
  objects the alarms use.

### Supporting changes

- `infra/stacks/api_stack.py`: exposed two previously-private attributes as
  public properties — `alb` (the `ApplicationLoadBalancer`) and
  `target_group` (the `ApplicationTargetGroup` returned by
  `add_targets(...)`, needed because `UnHealthyHostCount` lives on the
  target group, not the load balancer).
- `infra/app.py`: imports and instantiates `MonitoringStack` after
  `api_stack`, `database_stack`, `queue_stack`, and `cache_stack`, passing
  each one's exposed constructs plus `config.db_multi_az` — the same
  constructor-injection pattern already used for `db_secret` /
  `openai_secret` / `flask_secret` into `ApiStack`.

No new application resources were created beyond the alerting topic, alarms,
and dashboard. Alarm thresholds, evaluation periods, and metric periods are
judgment calls sized to the current staging instance classes
(`db.t4g.micro`, `cache.t4g.micro`, 256 CPU / 512 MiB Fargate task) — revisit
if prod sizing changes materially.

## Synth verification

Environment: Python deps installed into an isolated `pip --target` scratch
directory (`$KIROCREW_SCRATCH/pydeps`, `aws-cdk-lib==2.144.0`,
`constructs==10.3.0`, matching `infra/requirements.txt`), referenced via
`PYTHONPATH` — no system Python packages touched. CDK CLI resolved from
`~/.local/node/bin/cdk` (already on the host). `JSII_RUNTIME_PACKAGE_CACHE=disabled`
was required because `~/.cache/aws/jsii/package-cache`'s parent directory has
unsafe ownership in this sandboxed environment — an environment quirk, not a
code issue.

```
$ cdk synth RecipeMate-Staging-Monitoring -c env=staging
```

**Result: clean synth, exit 0.** Produces `AlertingTopic` (SNS), 17 CloudWatch
alarms, and 1 dashboard (`RecipeMate-Staging-Monitoring-overview`,
confirmed 7 widget rows / 14 widgets in the synthesized `DashboardBody`),
with `AlertingTopicArn` and `MonitoringDashboardName` as stack outputs. All
cross-stack references resolve as CloudFormation `Fn::ImportValue`s against
`RecipeMate-Staging-Api`, `RecipeMate-Staging-Database`,
`RecipeMate-Staging-Queue`, and `RecipeMate-Staging-Cache` — confirming the
constructor-injection wiring in `app.py` is correct.

Also ran `cdk synth RecipeMate-Prod-Monitoring -c env=prod` during
development to confirm the prod path (where `db_multi_az=True` adds the
18th alarm, `RdsFailoverEventAlarm`) also synths clean.

### Pre-existing, unrelated synth limitation (not introduced by this change)

`cdk synth RecipeMate-Staging-Database` (and `-Cache`, `-Api`) **fail when
synthesized as a standalone target**, with:

```
ERROR Need to perform AWS calls for account 111111111111, but no credentials
have been configured (Construct Annotations)
```

This is CDK's availability-zone lookup for `ec2.Vpc(..., max_azs=2)` in
`DatabaseStack`/`CacheStack`/`ApiStack`, which needs real AWS credentials (or
cached context) to resolve AZ names when that stack is the direct synth
target. It reproduces identically on `main`, before this change, and is
unaffected by `MonitoringStack`'s existence. `cdk synth
RecipeMate-Staging-Monitoring` itself builds the full app tree (including
those three stacks as in-memory constructs) and succeeds, which is the
synth path this task's "done when" criterion cares about — the new stack's
own synth is clean. A full `cdk synth --all` would need real AWS credentials
or `cdk.context.json` entries for the VPC AZ lookups; that's an existing gap
unrelated to TASK-8.7.

## Not done (explicit follow-ups)

- **No real SNS subscription** on `AlertingTopic` — ships with zero
  subscribers. An operator must run, post-deploy:
  ```
  aws sns subscribe --topic-arn <AlertingTopicArn> \
      --protocol email --notification-endpoint ops@recipemate.me
  ```
- No `cdk deploy` was run (out of scope per task constraints) — alarm
  thresholds are therefore unverified against real traffic/metrics. The
  task's "done when" synthetic-5xx-alerts-as-expected check is a post-deploy
  manual verification step.
