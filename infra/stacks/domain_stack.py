"""
DomainStack: hosted-zone lookup and the us-east-1 ACM certificates that other
stacks need for the custom domains under ``recipemate.me`` (TASK-8.9).

The domain is already registered, but the Route 53 hosted zone is **not**
created yet in this account — ``HostedZone.from_lookup`` is used (never
``HostedZone`` / a new zone) on the assumption the zone exists by deploy
time. A lookup requires CDK context (an environment-agnostic account/region or
cached ``cdk.context.json`` entry resolved by the CLI against real AWS
credentials), so ``cdk synth`` without credentials is expected to fail here —
see the ``docs/operational-readiness.md`` OR-9 note and the verification
record under ``.agents/tasks/`` for how to confirm this stack is otherwise
sound without deploying.

Why a dedicated stack: CloudFront (``WebStack``) and the Cognito Hosted UI
custom domain (``AuthStack``) both require their ACM certificate in
**us-east-1**, while the rest of RecipeMate's infra deploys to **us-east-2**
(TASK-8.1). A single CDK app can only assign one explicit ``env`` per stack,
so the us-east-1 certs are issued in their own stack and threaded into the
us-east-2 stacks as cross-region references (``cross_region_references=True``
on every stack in the reference chain, set in ``infra/app.py``).

Properties exposed for other stacks:
  - ``hosted_zone``   – the looked-up ``IHostedZone`` for ``recipemate.me``.
  - ``web_certificate`` – us-east-1 cert for ``recipemate.me`` + ``www.recipemate.me``
    (CloudFront, ``WebStack``).
  - ``auth_certificate`` – us-east-1 cert for ``auth.recipemate.me`` (Cognito
    Hosted UI custom domain, ``AuthStack``).
"""
from __future__ import annotations

from aws_cdk import (
    Stack,
    aws_certificatemanager as acm,
    aws_route53 as route53,
)
from constructs import Construct


class DomainStack(Stack):
    """
    Creates (all in **us-east-1**, regardless of the app's default region):
      - A lookup reference to the existing ``recipemate.me`` Route 53 hosted
        zone via ``HostedZone.from_lookup`` — this stack never creates a zone.
      - A DNS-validated ACM certificate for ``recipemate.me`` +
        ``www.recipemate.me``, used by ``WebStack``'s CloudFront distribution.
      - A DNS-validated ACM certificate for ``auth.recipemate.me``, used by
        ``AuthStack``'s Cognito Hosted UI custom domain.

    Both certificates use ``CertificateValidation.from_dns(hosted_zone)``, so
    CDK writes the validation CNAME records into the looked-up zone directly
    and the certs auto-renew (DNS validation records stay in place).
    """

    #: The registered apex domain. Centralised here so every consumer of this
    #: stack's outputs derives names from one constant.
    DOMAIN_NAME: str = "recipemate.me"

    def __init__(self, scope: Construct, id: str, **kwargs) -> None:
        super().__init__(scope, id, **kwargs)

        # ------------------------------------------------------------------ #
        # Hosted zone — LOOKUP ONLY. The zone is not created yet in this     #
        # account; this assumes it exists by deploy time (TASK-8.9 caveat).  #
        # ------------------------------------------------------------------ #
        self._hosted_zone = route53.HostedZone.from_lookup(
            self,
            "RecipeMateZone",
            domain_name=self.DOMAIN_NAME,
        )

        # ------------------------------------------------------------------ #
        # Web cert (CloudFront requires us-east-1) — recipemate.me + www     #
        # ------------------------------------------------------------------ #
        self._web_certificate = acm.Certificate(
            self,
            "WebCertificate",
            domain_name=self.DOMAIN_NAME,
            subject_alternative_names=[f"www.{self.DOMAIN_NAME}"],
            validation=acm.CertificateValidation.from_dns(self._hosted_zone),
        )

        # ------------------------------------------------------------------ #
        # Cognito Hosted UI cert (also requires us-east-1) — auth subdomain  #
        # ------------------------------------------------------------------ #
        self._auth_certificate = acm.Certificate(
            self,
            "AuthCertificate",
            domain_name=f"auth.{self.DOMAIN_NAME}",
            validation=acm.CertificateValidation.from_dns(self._hosted_zone),
        )

    # ---------------------------------------------------------------------- #
    # Public properties                                                       #
    # ---------------------------------------------------------------------- #

    @property
    def hosted_zone(self) -> route53.IHostedZone:
        """The looked-up ``recipemate.me`` Route 53 hosted zone."""
        return self._hosted_zone

    @property
    def web_certificate(self) -> acm.Certificate:
        """us-east-1 cert for ``recipemate.me`` + ``www.recipemate.me`` (CloudFront)."""
        return self._web_certificate

    @property
    def auth_certificate(self) -> acm.Certificate:
        """us-east-1 cert for ``auth.recipemate.me`` (Cognito Hosted UI)."""
        return self._auth_certificate
