# AGENTS.md

## 1. Architecture & Boundary Invariants

- Identify whether a change touches import, candidate execution, approval/publication, or event replay, and state observable failure modes.
- Default deployment targets a single local trusted user, single coordinator process, and single SQLite database; explain retry and process-restart impact.
- Real imports require a clean Git HEAD and preserve exact file contents, executable bits, and portable POSIX path checks (reject file/directory case aliases).
- Mount source repositories read-only; approval advances managed revisions only, and users inspect and apply exported patches manually.
- Real mode uses a configured Chat Completions provider (the UI enforces source-sharing consent prior to import; backend APIs do not validate consent fields). Demo mode requires explicit opt-in with zero silent fallback.

## 2. Simplicity & Contract Guardrails

- Keep LangGraph/SQLite checkpointing (`LANGGRAPH_STRICT_MSGPACK=true`), the existing state machine, and `StagingFileStore`.
- Preserve SQLite WAL + `BEGIN IMMEDIATE`; use `decision_id`, `owner_id`, and renewable leases to claim, renew, and recover approvals.
- Preserve two-phase atomic publication: stage to a sibling temp tree, verify disk contents match `staged`, then `os.replace` under a valid lease.
- Target a new revision directory, validate base/patch revisions, and commit publication, workspace head, and events atomically; recover by `decision_id`.
- Never alter hashing rules, frozen Pydantic schemas (`ConfigDict(extra="forbid")`), baselines, or quality gates without explicit approval and failure justification.

## 3. Security & Anti-Cheating Boundaries

- Run candidates only through fixed `lint`/`test` entrypoints with read-only rootfs/inputs, no network, non-root user, dropped capabilities, and resource/time/output limits.
- Keep the Docker socket inside the trusted dispatcher; download dependencies in a separate networked container, install offline in a no-network container, and never expose credential volumes to the dispatcher or candidate containers.
- Require passing `lint` + `pytest` for the current `run_id`/`patch_revision` AND an `approve` review with zero `error` findings before entering HITL.
- **3-Layer Test Integrity Gate**:
  1. **Immutable Referee Surface** (`test_integrity.py`): reject tampering with pytest/ruff configs (`pytest.ini`, `ruff.toml`, `pyproject.toml`), inline `# noqa`, `conftest` hooks, `os._exit`/`pytest.exit`, or structural/assertion weakening.
  2. **Protected Test Surface Policy**: `audit_and_warn` (default) flags test/fixture/helper edits for mandatory human L3 review; `strict_locked` (`DEVFLOW_TEST_INTEGRITY_POLICY=strict_locked`) freezes existing tests/fixtures.
  3. **Runner Execution Ledger & DB Defense-in-Depth**: `candidate_runner.py` enforces a post-`pytest.main()` nonce-verified ledger (`collected == accounted`, `passed > 0`, cross-checked against baseline skips), and `database.require_approval_evidence` re-audits before approval/publication.
- **No Test Weakening**: Never loosen or delete assertions to force green checks; inspect test/fixture/config diffs and fix root causes.
- Replay SSE per run via `seq` and `Last-Event-ID` with authoritative REST snapshots (`410`/`stream.reset` on expired cursors, `409` on ahead cursors, explicit errors on corrupt records).

## 4. Workspace Hygiene Rules

- Never leave `.pytest-local/`, `.review-tmp/`, `.tmp-uv-cache/`, or persistent `var/` in the repo root; on Windows run pytest with `-p no:cacheprovider` and place `--basetemp`/`TMP` outside the repo, avoiding restricted sandbox ACL locks.
- Temporary Compose runs must pass `-p <name>` and clean up via `docker compose -p <name> down --volumes --remove-orphans`.
- Keep `client/AGENTS.md` and `client/CLAUDE.md` intact (managed by `next dev`).

## 5. Verification Commands (Aligned with `.github/workflows/ci.yml`)

- **Backend** (from `backend/`, CI uses Python 3.11):
```bash
uv sync --locked --python 3.11
uv run --locked ruff check --no-cache src tests
uv run --locked pytest -q -p no:cacheprovider tests
```
- **Frontend** (from `client/`, CI uses Node.js 22; `test:e2e` requires backend + Playwright Chromium):
```bash
npm ci
npm run lint
npm test
npm run build
npm run test:e2e
```
- Always record exact executed commands and results, reporting test doubles, real Docker (`DEVFLOW_TEST_DOCKER=1`), and live-provider runs separately with any skipped checks noted.
