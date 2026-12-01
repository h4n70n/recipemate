# Verification note — TASK-8.5 End-to-end tests

Branch: `feat/task-8-5-e2e` (worktree `task-8-5-e2e`, cut from `main` including
all merged Phase 8 work through TASK-8.11).

## What was added

- `tests/e2e/test_critical_path.py` + `tests/e2e/__init__.py` — a critical-path
  suite covering: sign-in → create recipe → presigned upload → extract (mocked
  OpenAI) → poll `extraction-status` → heuristic search (`GET /search`) → LLM
  search (`POST /search/llm`, mocked) → cook log create → `cook_count`/
  `avg_rating` recalculation verified through `GET /recipes/{id}`.
- `pytest.ini` — registered an `e2e` marker (selective runs via `-m e2e` /
  `-m "not e2e"`); the suite still runs in the default `pytest` invocation.
- `docs/operational-readiness.md` (OR-4) — checked off the subtasks this suite
  satisfies today and documented the two-mode design and why staging-mode is
  not exercised yet.
- `infra/stacks/pipeline_stack.py` — added a documentation-only comment on
  where a dedicated `E2eGate` CodeBuild stage should go once a staging deploy
  stage exists (between staging deploy and the prod `Approval` action). No
  pipeline behavior changed.
- `.kiro/specs/recipemate/tasks.md` (gitignored in the main repo; tracked here
  with `git add -f`, mirroring a prior Phase 8 task's pattern) — TASK-8.5
  checked off except the pipeline-wiring subtask, which stays open pending a
  real staging deploy stage.

## Why staging mode isn't exercised

The spec and `docs/operational-readiness.md` OR-4 both call for this suite to
run "against the staging API base URL." No staging deployment exists:
TASK-8.4 built the `PipelineStack` and TASK-8.9 wired the domain, but nobody
has run `cdk bootstrap`/`cdk deploy` against a real AWS account from this
pipeline yet (confirmed via `docs/operational-readiness.md`'s own OR-3 synth
note: "Live `cdk bootstrap`/`cdk deploy` ... are deferred to the operator").
Pointing an HTTP client at a staging URL today would hit nothing real.

The suite is built in two modes behind one env var (`E2E_API_BASE_URL`) so the
same assertions already run in CI today (in-process, fully offline, following
this repo's standard `tests/conftest.py` fixture + `moto` + mocked-OpenAI
conventions) and will run unchanged against a real staging API once one
exists — no suite rewrite needed later, only setting the env var in the new
pipeline gate.

## Test run

```
pip install --target <scratch>/pydeps-task85 -r requirements.txt -r requirements-dev.txt
# botocore/urllib3 OpenSSL GEN_EMAIL AttributeError hit as documented; fixed with:
pip install --target <scratch>/pydeps-task85 --upgrade pyopenssl cryptography
PYTHONPATH=<scratch>/pydeps-task85 python3 -m pytest -q
```

Result:

```
335 passed, 1 skipped in 10.92s
```

Baseline was 334 passing on `main`. New total: 335 passed (2 new tests: the
in-process critical-path test, which passes, and the real-mode test, which is
`skipif`'d — reported as the 1 skipped — because `E2E_API_BASE_URL` is unset).
No existing test changed behavior; no regressions.
