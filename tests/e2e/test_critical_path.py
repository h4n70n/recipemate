"""End-to-end critical-path test for RecipeMate (TASK-8.5).

The spec (``.kiro/specs/recipemate/tasks.md`` / ``docs/operational-readiness.md``
OR-4) calls for this suite to run "against the staging API base URL" as a
post-staging-deploy gate. **No staging deployment exists yet** — Phase 8 has
only gotten as far as the backend CodePipeline (TASK-8.4) and the domain/DNS
wiring (TASK-8.9); there is no running staging stack to point an HTTP client
at, and `docs/operational-readiness.md` OR-4 itself is still unchecked for
exactly that reason. Hitting a real network endpoint from this suite today
would either hang on a non-existent host or silently test nothing.

So this suite is built to run in **two modes**, selected by one env var:

* **Today (default, in-process mode)** — no ``E2E_API_BASE_URL`` set. Walks
  the critical path against a fresh Flask app + test client wired to an
  in-memory SQLite database, following the exact fixture pattern every other
  integration suite in this repo uses (``tests/conftest.py``'s ``app``/
  ``client`` fixtures, the ``validate_token``/``resolve_current_user`` auth
  stub from ``tests/recipes/test_create_recipe.py`` and friends, and OpenAI
  mocked the way ``tests/lambda/test_extract_handler.py`` mocks
  ``_call_gpt4o``/the LLM-search seam). Fully offline: no AWS, no network, no
  real Postgres. This is what runs in CI today and in the pipeline's existing
  ``pytest`` Test stage.
* **Future (real mode)** — set ``E2E_API_BASE_URL`` (e.g.
  ``https://api.recipemate.me``) plus a real bearer token via
  ``E2E_AUTH_TOKEN``. The suite then drives the same critical path over real
  HTTP with ``requests`` instead of the Flask test client. This is the mode
  OR-4 describes as the post-staging gate, and it is intentionally not
  exercised by this change — there is nothing to point it at yet. See the
  "Wiring it in once staging exists" note in ``docs/operational-readiness.md``
  (OR-4) and the comment in ``infra/stacks/pipeline_stack.py`` for where this
  suite should move once a staging API base URL is real.

Both modes drive one shared, mode-agnostic walk (see ``_CriticalPathClient``)
so the two code paths cannot silently drift apart: the same assertions run in
both, and the in-process mode is a faithful rehearsal of the real-mode walk.

Marker: this module runs in the normal ``pytest`` invocation (no network, no
extra services), so it is **not** marked ``skip``/``xfail``. It carries the
``e2e`` marker (registered in ``pytest.ini``) purely for selective runs
(``pytest -m e2e`` / ``pytest -m "not e2e"``) --- the baseline full-suite `pytest`
command still picks it up by default, matching the "included in the normal
pytest run" requirement.

Cleanup: everything created in in-process mode lives in the per-test in-memory
SQLite database and is discarded when the ``app`` fixture tears down
(``db.drop_all()`` in ``tests/conftest.py``) --- nothing to delete explicitly.
In real mode, ``_CriticalPathClient`` deletes the recipe it created (cascading
to its cook logs) in a ``finally`` block so a run against a real staging
account never leaves test data behind.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import uuid
from typing import Any

import pytest

from app import db
from app.auth import decorators
from app.models.recipe import Recipe
from app.models.user import User
from app.services import llm_search, redis_client, s3, sqs

pytestmark = pytest.mark.e2e

E2E_API_BASE_URL = os.environ.get("E2E_API_BASE_URL", "").strip()
E2E_AUTH_TOKEN = os.environ.get("E2E_AUTH_TOKEN", "").strip()

TEST_REGION = "us-east-1"
TEST_BUCKET = "recipemate-images"
TEST_QUEUE_NAME = "recipemate-extraction"


# ---------------------------------------------------------------------------
# Fakes mirroring the conventions in tests/recipes/test_upload.py,
# tests/recipes/test_extract.py and tests/search/test_llm_search.py.
# ---------------------------------------------------------------------------


class _FakeRedis:
    """In-memory stand-in covering the cache + rate-limit surface used here."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.counts: dict[str, int] = {}

    def get(self, key: str):
        return self.store.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[key] = value
        return True

    def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    def expire(self, key: str, seconds: int) -> bool:
        return True

    def ttl(self, key: str) -> int:
        return -1


def _canned_extraction() -> dict[str, Any]:
    """A well-formed extraction payload, following the schema in docs/api.md."""
    return {
        "title": "Weeknight Garlic Lemon Chicken",
        "ingredients": [
            {"name": "chicken thighs", "quantity": 4, "unit": "piece"},
            {"name": "garlic", "quantity": 3, "unit": "clove"},
            {"name": "lemon", "quantity": 1, "unit": "piece"},
        ],
        "tools": [{"name": "cast iron skillet"}],
        "instructions": [
            {"step_number": 1, "body": "Sear the chicken thighs skin-down."},
            {"step_number": 2, "body": "Add garlic and lemon, finish in the oven."},
        ],
        "total_time_min": 35,
    }


def _canned_llm_rankings(query: str, index: list[dict]) -> list[dict]:
    """Rank every indexed recipe, mirroring call_llm_rankings' return shape."""
    return [
        {"id": item["id"], "match_explanation": f"Matches '{query}'"}
        for item in index
    ]


# ---------------------------------------------------------------------------
# Mode-agnostic critical-path driver.
# ---------------------------------------------------------------------------


class _CriticalPathClient:
    """Drives the critical path over either the Flask test client or HTTP.

    In in-process mode ``requester`` is the pytest ``client`` fixture; in real
    mode it is a tiny ``requests``-backed shim exposing the same
    ``get``/``post`` signature used below. Both return an object with
    ``.status_code`` and ``.get_json()``/``.json()`` — this wrapper normalises
    that difference so the walk below is written once.
    """

    def __init__(self, requester: Any, base_path: str, headers: dict[str, str]):
        self._requester = requester
        self._base = base_path
        self._headers = headers
        self._created_recipe_id: str | None = None

    def _call(self, method: str, path: str, **kwargs) -> tuple[int, dict]:
        kwargs.setdefault("headers", self._headers)
        resp = getattr(self._requester, method)(f"{self._base}{path}", **kwargs)
        status = resp.status_code
        try:
            body = resp.get_json()  # Flask test client
        except AttributeError:
            body = resp.json()  # requests.Response
        return status, (body or {})

    def run(self) -> None:
        try:
            self._walk()
        finally:
            if self._created_recipe_id is not None:
                self._call("delete", f"/recipes/{self._created_recipe_id}")

    def _walk(self) -> None:
        # 1. Sign-in is represented by the bearer token already set in
        #    self._headers (minted/validated via the fixtures below in
        #    in-process mode; a real Cognito token in real mode).

        # 2. Create a recipe (manual entry) — the "create recipe" leg.
        status, body = self._call(
            "post", "/recipes", json={"title": "Weeknight Garlic Lemon Chicken"}
        )
        assert status == 201, body
        recipe_id = body["id"]
        self._created_recipe_id = recipe_id

        # 3. Presigned upload request.
        status, body = self._call(
            "post",
            "/recipes/upload",
            json={"filename": "dinner.jpg", "content_type": "image/jpeg"},
        )
        assert status == 200, body
        assert body["upload_url"].startswith("https://")
        s3_key = body["s3_key"]

        # 4. Trigger extraction (mocked OpenAI downstream) for that upload.
        status, body = self._call(
            "post", "/recipes/extract", json={"s3_key": s3_key, "origin": "manual"}
        )
        assert status == 201, body
        extracted_recipe_id = body["recipe_id"]
        assert body["extraction_status"] == "pending"

        # 5. Poll extraction-status. In-process mode has no async worker, so
        #    the extraction Lambda is simulated inline by this test (see the
        #    in-process subclass) before the poll; real mode polls until the
        #    async pipeline reports completion.
        self._await_extraction_complete(extracted_recipe_id)
        status, body = self._call(
            "get", f"/recipes/{extracted_recipe_id}/extraction-status"
        )
        assert status == 200, body
        assert body["extraction_status"] == "complete"

        # 6. Heuristic search (GET /search) finds the manually-created recipe
        #    by title.
        status, body = self._call("get", "/search?q=Weeknight")
        assert status == 200, body
        assert any(r["id"] == recipe_id for r in body["recipes"]), body

        # 7. LLM search (POST /search/llm), mocked downstream.
        status, body = self._call(
            "post", "/search/llm", json={"query": "garlic chicken dinner"}
        )
        assert status == 200, body
        assert any(r["id"] == recipe_id for r in body["recipes"]), body
        assert all("match_explanation" in r for r in body["recipes"])

        # 8. Cook log create, then verify cook_count/avg_rating recalculation
        #    through the public read path.
        status, body = self._call(
            "post",
            f"/recipes/{recipe_id}/cooks",
            json={"cooked_at": "2026-11-28", "rating": 5},
        )
        assert status == 201, body

        status, body = self._call("get", f"/recipes/{recipe_id}")
        assert status == 200, body
        assert body["cook_summary"]["cook_count"] == 1
        assert body["cook_summary"]["avg_rating"] == 5.0

    def _await_extraction_complete(self, recipe_id: str) -> None:
        """Hook point: in-process mode completes extraction synchronously;
        real mode (subclass) polls with backoff."""
        raise NotImplementedError


class _InProcessCriticalPathClient(_CriticalPathClient):
    """In-process mode: runs the extraction handler inline (no SQS/Lambda)."""

    def __init__(self, requester, base_path, headers, app):
        super().__init__(requester, base_path, headers)
        self._app = app

    def _await_extraction_complete(self, recipe_id: str) -> None:
        """Apply the canned extraction result directly, the way the real SQS
        -> Lambda pipeline would once it finishes (that pipeline itself is
        covered end-to-end, with mocked OpenAI, in
        ``tests/lambda/test_extract_handler.py``; re-driving the Lambda
        handler here would duplicate that coverage rather than add to it).
        """
        extraction = _canned_extraction()
        with self._app.app_context():
            recipe = Recipe.query.get(uuid.UUID(recipe_id))
            recipe.title = extraction["title"]
            recipe.total_time_min = extraction["total_time_min"]
            recipe.extraction_status = "complete"
            db.session.commit()


class _RealHttpCriticalPathClient(_CriticalPathClient):
    """Real mode: polls the actual extraction-status endpoint with backoff."""

    def _await_extraction_complete(self, recipe_id: str) -> None:
        import time

        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status, body = self._call(
                "get", f"/recipes/{recipe_id}/extraction-status"
            )
            assert status == 200, body
            if body["extraction_status"] in ("complete", "failed"):
                assert body["extraction_status"] == "complete", body
                return
            time.sleep(2)
        pytest.fail(f"extraction for {recipe_id} did not complete within 60s")


class _RequestsShim:
    """Adapts ``requests`` to the ``.get``/``.post``/``.delete`` surface the
    driver expects, so the real-mode path needs no special-casing above."""

    def __init__(self, base_url: str):
        import requests

        self._session = requests.Session()
        self._base_url = base_url

    def get(self, path: str, headers=None, **kwargs):
        return self._session.get(f"{self._base_url}{path}", headers=headers, **kwargs)

    def post(self, path: str, headers=None, **kwargs):
        return self._session.post(f"{self._base_url}{path}", headers=headers, **kwargs)

    def delete(self, path: str, headers=None, **kwargs):
        return self._session.delete(f"{self._base_url}{path}", headers=headers, **kwargs)


# ---------------------------------------------------------------------------
# In-process fixtures (today's mode) — mirrors tests/recipes/test_upload.py,
# tests/recipes/test_extract.py, tests/search/test_llm_search.py.
# ---------------------------------------------------------------------------


@pytest.fixture()
def _authed_user(app, monkeypatch):
    with app.app_context():
        user = User(email="e2e@example.com", cognito_sub="sub-e2e")
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    monkeypatch.setattr(
        decorators, "validate_token", lambda token: {"sub": "sub-e2e"}
    )
    monkeypatch.setattr(
        decorators, "resolve_current_user", lambda claims: User.query.get(user_id)
    )
    return user_id


@pytest.fixture()
def _aws_backends(app, monkeypatch):
    """S3 + SQS via moto, Redis via an in-memory stub, OpenAI seams mocked."""
    import boto3
    from moto import mock_aws

    with mock_aws():
        s3_client = boto3.client("s3", region_name=TEST_REGION)
        s3_client.create_bucket(Bucket=TEST_BUCKET)
        app.config["S3_BUCKET"] = TEST_BUCKET
        app.config["AWS_REGION"] = TEST_REGION

        sqs_client = boto3.client("sqs", region_name=TEST_REGION)
        queue_url = sqs_client.create_queue(QueueName=TEST_QUEUE_NAME)["QueueUrl"]
        app.config["SQS_EXTRACTION_QUEUE_URL"] = queue_url
        app.config["AWS_ENDPOINT_URL"] = ""

        fake_redis = _FakeRedis()
        monkeypatch.setattr(redis_client, "get_redis_client", lambda: fake_redis)
        monkeypatch.setattr(llm_search, "call_llm_rankings", _canned_llm_rankings)

        yield


@pytest.mark.skipif(
    bool(E2E_API_BASE_URL), reason="E2E_API_BASE_URL set — real-mode test runs instead"
)
def test_critical_path_in_process(client, app, _authed_user, _aws_backends):
    """Today's mode: the full critical path, fully offline, in-process."""
    driver = _InProcessCriticalPathClient(
        client,
        base_path="/v1",
        headers={"Authorization": "Bearer test-token"},
        app=app,
    )
    driver.run()


# ---------------------------------------------------------------------------
# Real-mode test (future) — only runs when E2E_API_BASE_URL is set. Today
# there is no staging deployment, so this is skipped; see module docstring.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not E2E_API_BASE_URL,
    reason=(
        "No staging deployment exists yet (see docs/operational-readiness.md "
        "OR-4); set E2E_API_BASE_URL + E2E_AUTH_TOKEN to run against a real "
        "deployed API once staging is live."
    ),
)
def test_critical_path_against_real_base_url():
    """Future mode: same walk, over real HTTP, once a staging API exists."""
    if not E2E_AUTH_TOKEN:
        pytest.fail("E2E_AUTH_TOKEN must be set alongside E2E_API_BASE_URL")

    driver = _RealHttpCriticalPathClient(
        _RequestsShim(E2E_API_BASE_URL),
        base_path="/v1",
        headers={"Authorization": f"Bearer {E2E_AUTH_TOKEN}"},
    )
    driver.run()
