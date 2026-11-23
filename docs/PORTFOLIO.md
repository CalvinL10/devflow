# DevFlow portfolio notes

This page turns the repository's implementation evidence into honest resume and interview
language. It intentionally describes only behavior supported by the current source and tests.

## One-line project description

Built a local-first code-change approval workflow that persists orchestration state,
replays realtime events after disconnects, validates generated candidates in constrained
Docker containers, and atomically publishes approved workspace revisions.

## Resume bullets

Choose three or four bullets that fit the role and the space available:

- Built a human-in-the-loop approval workflow with FastAPI, LangGraph checkpoints, and
  SQLite, persisting run state, patches, check/review artifacts, decisions, and domain
  events across process restarts.
- Designed a durable SSE protocol with monotonic sequence numbers, `Last-Event-ID` replay,
  bounded history, expired-cursor recovery, UTF-8 chunk handling, and exponential-backoff
  reconnects while keeping REST snapshots authoritative.
- Implemented an integer-revision managed workspace with system-derived candidate paths,
  link/path traversal defenses, staging validation, and recoverable atomic publication so
  candidate execution never mutates the published revision.
- Added idempotent approval decisions and renewable resume leases, with independent-process
  tests covering duplicate requests, interrupted checkpoints, lease loss, and publication
  recovery windows.
- Isolated candidate lint/test execution in constrained Docker containers using read-only
  inputs and root filesystem, no network, dropped capabilities, non-root execution, and
  CPU, memory, PID, time, and output limits; kept Docker-socket access in a separate local
  dispatcher rather than the API container.
- Built a deterministic 3-layer test-integrity gate enforcing an immutable referee surface
  (pytest/ruff configs, `# noqa`, hooks, `os._exit`, assertion weakening), configurable
  protected test-surface policies (`audit_and_warn` vs `strict_locked`), a post-`pytest.main()`
  nonce-verified execution ledger, and SQLite approval-evidence re-verification.
- Delivered a Next.js workbench with persisted event timeline, approval controls, and a
  Monaco diff viewer with worker and raw-text fallbacks; covered client behavior with Node
  unit tests and Playwright acceptance tests.

## Short project entry

**DevFlow — Durable code-change approval workflow**

Python, FastAPI, LangGraph, SQLite, Next.js, React, Docker, Playwright

Engineered a reproducible local workflow that turns a task into a candidate patch via a
Chat Completions-compatible provider (or explicit deterministic demo), runs isolated checks
and review, pauses for a persisted human decision, and publishes an approved workspace
revision. Focused on restart recovery, idempotency, event replay, and explicit trust
boundaries rather than claiming unattended AI autonomy.

## Interview walkthrough

1. Start with scope: one trusted local user, one API worker, SQLite, a configured Chat
   Completions-compatible provider (with workbench-enforced source-sharing confirmation and
   separate credential storage), and an explicit opt-in deterministic mock demo with no
   silent fallback.
2. Trace one run through plan, code, candidate materialization, lint/test, review, approval,
   and publication. Show that the candidate and published workspace are distinct, and that
   original repositories stay mounted read-only.
3. Disconnect and reload the workbench. Explain how persisted event sequence numbers and
   REST reconciliation prevent stale snapshots and missed timeline entries.
4. Approve a run, then point to the decision idempotency key, renewable resume lease,
   checkpoint, publication record, and atomic rename used for recovery.
5. Explain the runner and verification boundaries: fixed actions, constrained containers, and a
   Compose-only local dispatcher holding Docker access, paired with the 3-layer test-integrity
   gate (`test_integrity.py`, `candidate_runner.py` execution ledger, and DB approval guard).
   State clearly that container isolation is defense in depth, and explicitly acknowledge the
   gate's three fundamental residual boundaries: overfitting to visible tests (requires hidden
   tests or human diff review), semantic intent on allowed test edits under `audit_and_warn`
   (escalated as warnings to HITL, while `strict_locked` freezes existing tests/fixtures), and in-process Python
   address-space sharing during pytest execution.
6. Close with tradeoffs: no automated revise loop, authentication, multi-user isolation,
   background queue, multi-worker writes, or high availability yet; Windows NTFS bind mounts
   with synthetic executable bits remain unsupported for real-project imports.

## Evidence and wording guardrails

Repository evidence lives in `README.md` under **Development and evidence** and in
`docs/GITHUB_RELEASE.md`. Before quoting test, CI, or live-provider results, use results
from the exact commit and scope being presented. A checked-in GitHub Actions workflow is not
evidence of a successful hosted run.

Do not describe this project as a multi-agent system, an unattended autonomous coding agent,
a complete security sandbox, a production-ready review platform, or a high-availability
service. Prefer: durable human-in-the-loop approval workflow, explicit provider/demo
separation, constrained container execution, persisted SSE replay, versioned workspace, and
recoverable atomic publication.

## GitHub repository description and topics

Suggested About description:

> Durable human-in-the-loop code-change workflow with persisted SSE replay, constrained Docker checks, and recoverable workspace publication.

Suggested topics:

`fastapi`, `langgraph`, `nextjs`, `sqlite`, `docker`, `sse`, `human-in-the-loop`,
`workflow-engine`, `playwright`, `reliability-engineering`
