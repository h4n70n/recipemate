"""RecipeMate Flask application factory."""

import logging
import uuid

from flask import Flask, g, jsonify, request
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from werkzeug.middleware.proxy_fix import ProxyFix

from app.config import get_config

# Shared SQLAlchemy instance — imported by models
db: SQLAlchemy = SQLAlchemy()

#: Request-id logging (OWASP A09): every log line emitted during a request
#: carries the same per-request id so entries from one call can be correlated
#: without ever logging secrets or PII (the id is a random uuid4, nothing
#: derived from the caller's identity or payload).
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [request_id=%(request_id)s] %(name)s: %(message)s",
)


class _RequestIdLogFilter(logging.Filter):
    """Inject the active request's id into every log record.

    Falls back to ``"-"`` outside a request context (startup/shutdown logs,
    background code) so the format string above never raises a KeyError.
    """

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        record.request_id = getattr(g, "request_id", "-") if g else "-"
        return True


logging.getLogger().addFilter(_RequestIdLogFilter())


def create_app(config_name: str | None = None) -> Flask:
    """Create and configure a Flask application instance.

    Args:
        config_name: One of ``"local"``, ``"staging"``, or ``"prod"``.
            Defaults to the value of the ``FLASK_ENV`` environment variable,
            or ``"local"`` if that is not set.

    Returns:
        A fully configured :class:`flask.Flask` application instance.
    """
    app = Flask(__name__)

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    config = get_config(config_name)
    app.config.from_object(config)

    # ------------------------------------------------------------------
    # Reverse-proxy awareness (OWASP A02). The app sits behind an ALB and/or
    # CloudFront in staging/prod, both of which terminate TLS and forward the
    # original scheme via X-Forwarded-Proto. ProxyFix makes Flask trust that
    # header (and X-Forwarded-For/Host/Port) from exactly one upstream hop, so
    # request.is_secure / url_for generate https:// URLs and any
    # scheme-sensitive logic sees the real client-facing protocol instead of
    # the private http hop between the proxy and the container. x_for=1 is
    # intentionally conservative (ALB is the only hop we trust); it is a no-op
    # locally where there is no proxy in front of the dev server.
    app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
        app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1
    )

    # ------------------------------------------------------------------
    # CORS (OWASP A05) — explicit allow-list, no wildcard. Scoped to the
    # versioned API prefix; credentials are bearer tokens in the
    # Authorization header (not cookies), so supports_credentials stays off.
    # ------------------------------------------------------------------
    CORS(
        app,
        origins=app.config["CORS_ALLOWED_ORIGINS"],
        supports_credentials=False,
    )

    # ------------------------------------------------------------------
    # Extensions
    # ------------------------------------------------------------------
    db.init_app(app)

    # ------------------------------------------------------------------
    # Request-id logging (OWASP A09): assign a per-request id up front and
    # log method/path/status — never headers, bodies, tokens, or other PII —
    # so production logs stay correlatable without leaking secrets.
    # ------------------------------------------------------------------
    @app.before_request
    def _assign_request_id():  # type: ignore[return-value]
        g.request_id = uuid.uuid4().hex
        app.logger.info("request start method=%s path=%s", request.method, request.path)

    @app.after_request
    def _log_request_completion(response):  # type: ignore[return-value]
        app.logger.info(
            "request complete method=%s path=%s status=%s",
            request.method,
            request.path,
            response.status_code,
        )
        response.headers["X-Request-Id"] = getattr(g, "request_id", "-")
        return response

    # ------------------------------------------------------------------
    # Error handlers
    # ------------------------------------------------------------------
    from app.auth import AuthError  # noqa: PLC0415

    @app.errorhandler(AuthError)
    def handle_auth_error(error: AuthError):  # type: ignore[return-value]
        """Render an :class:`AuthError` as a JSON error response.

        Args:
            error: The raised authentication error.

        Returns:
            JSON ``{"error": <message>}`` with the error's HTTP status code.
        """
        return jsonify({"error": error.message}), error.status_code

    # ------------------------------------------------------------------
    # Blueprints
    # ------------------------------------------------------------------
    from app.routes.recipes import recipes_bp  # noqa: PLC0415
    from app.routes.search import search_bp  # noqa: PLC0415
    from app.routes.cooks import cooks_bp  # noqa: PLC0415
    from app.routes.tags import tags_bp  # noqa: PLC0415
    from app.routes.devices import devices_bp  # noqa: PLC0415

    app.register_blueprint(recipes_bp)
    app.register_blueprint(search_bp)
    app.register_blueprint(cooks_bp)
    app.register_blueprint(tags_bp)
    app.register_blueprint(devices_bp)

    # ------------------------------------------------------------------
    # Built-in endpoints
    # ------------------------------------------------------------------
    @app.get("/health")
    def health():  # type: ignore[return-value]
        """Liveness check endpoint.

        Returns:
            JSON ``{"status": "ok"}`` with HTTP 200.
        """
        return jsonify({"status": "ok"}), 200

    return app
