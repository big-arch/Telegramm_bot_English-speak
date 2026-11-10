# Active Companion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement task-by-task.

**Goal:** Deliver the approved active companion, daily practice, reliable replies and measurable progress, with an always-on Render deployment configuration.

**Architecture:** One Python bot process runs a durable database-backed initiative worker. Conversation memory, outgoing deliveries and incoming retries persist in SQLite/Postgres; no Redis or separate scheduler is required. Existing Telegram handlers and Mini App remain compatible.

**Tech Stack:** Python 3.12, aiogram, SQLAlchemy async, Alembic, aiohttp, pytest.

**Spec:** docs/superpowers/specs/2026-11-10-active-companion-design.md

## Global Constraints

- User approved action and selected active initiative, up to 3 messages per local day, not a delivery target.
- User subsequently selected Render. Prepare an always-on Render service configuration and instructions; do not change a live tariff, push, deploy or send live messages.
- Preserve SQLite and PostgreSQL compatibility, current providers, user data and old callbacks.
- No credentials in source/logs; settings default initiative off; individual opt-in and explicit timezone required.
- Slots 10–12, 15–17, 19–21 local; minimum 3 hours apart and 90 minutes since activity; pause after 2 unanswered initiatives.
- Memory every 5 new turns or after 30 minutes idle; exclude pre-clear history using a watermark.
- Unknown Telegram send outcome consumes slot and is never automatically resent.
- Use the existing isolated cloud checkout, no new worktree. Finish all authorized tasks without asking for another approval.

## Review Focus

- Restart during send: no duplicate initiative and no undelivered text represented as delivered history (Task 1).
- Concurrent user reply and scheduled initiative: recheck eligibility under same per-user serialization (Tasks 1, 3).
- Clear memory with active session: old transcript cannot silently repopulate stored memory (Task 1).
- Local midnight/DST: daily limits and metrics obey explicit zone; never catch up missed slots (Tasks 1, 2).
- Retry after persisted turn or quota boundary: no duplicate learning records, replay authorized only for the owner (Task 3).

### Task 1: Persistent memory, proactive conversations and Render runtime

**Files:** New bot/services/memory.py, bot/services/proactive.py, bot/handlers/companion.py, tests/test_companion.py, migration 0007; modify models, config, conversation history, router assembly, settings/menu, bot/__main__.py, .env.example, render.yaml, deploy/RENDER.md and README.md. Focused helper modules may split scheduler, persistence and locks where useful.

**Interfaces:** `memory.refresh(db, user, *, force=False, now=None)` and `memory.clear(db, user)`; `proactive.tick(bot, *, now=None)` for deterministic tests; `proactive.run(bot)` for lifecycle; shared `user_lock(user_id)` context manager keyed by database user id; async `proactive.history(db, session_id)` returns delivered initiative rows for merging with turns. Document actual signatures in report for later tasks.

- [x] Write failing tests for opt-in/zone, slot bounds and DST, two unanswered messages, no interrupted roleplay, restart/unknown, 429/403, grounded memory and clearing, delivered history, shutdown in all hosting modes.
- [x] Run `.venv/bin/pytest tests/test_companion.py -q`; record expected failures before implementation.
- [x] Implement models/migration, grounded structured memory with source quotes/turn IDs, expiring and deduplicated reasons, bounded provider calls and usage accounting. Recent conversation supplies context even without /finish. Use same user lock around worker and input processing. Distinguish unknown outgoing outcomes in history; never invent user turns.
- [x] Implement opt-in, 1/3/off, timezone selection, pause, view/clear memory accessible through settings. Preserve existing flows.
- [x] Integrate worker lifecycle into polling, polling+health and webhook; memory idle work must operate even when proactive sending disabled. Store durable slot selection, recheck eligibility before send, no stale catch-up, no retries for unknown outcomes.
- [x] Prepare Render always-on plan with Postgres and enabled worker environment setting in deployment configuration; explain paid non-sleeping plan requirement, existing-service dashboard steps, one replica and diagnostics. No live deployment. Keep Docker local workflow functional.
- [x] Run focused tests, full pytest suite, JS test, migration upgrade/downgrade on disposable DB; commit and report evidence.

### Task 2: Fast onboarding, daily plan, progress and aggregate analytics

**Files:** New bot/services/daily.py, bot/services/progress.py, bot/handlers/daily.py, tests/test_daily.py; modify start, progress, menu/keyboards, stats/repositories and models with migration 0008 as necessary. Integrate proactive practice invitations with persisted daily plan.

**Interfaces:** `daily.get_or_create(db, user, *, now=None)` produces persistent local-day plan; daily handler exposes `/today` and existing menu action. Use Task 1 memory, locks, timezone and outgoing records; inspect report first.

- [x] Write failing tests for immediate first conversation (Emma/A2), returning /start preserving choices/session, stable daily plan and completion from real actions, explicit-zone dates, weekly metrics minimum 5 valid turns per period, rates per 100 words, one attributed reply per outgoing initiative within 24h.
- [x] Run focused tests to establish RED.
- [x] Implement first question + configuration option, existing onboarding callbacks compatible. Add /today and menu action; daily conversation + weak category + up to 3 due cards; actual completion persisted or derived from timestamps, no false claim of yesterday's vocabulary.
- [x] Implement 7-day versus preceding 7-day local comparison with denominator checks and voice-only WPM. Remove misleading raw-error trend claims from touched progress surfaces.
- [x] Implement idempotent event capture for first finished conversation, debrief, card review, initiative and answer; aggregate next-day and later retention. Keep individual text out of /stats. Make proactive practice generation use the same daily plan.
- [x] Run focused and full tests, JS flow, migration check, commit and write report with interfaces.

### Task 3: Recoverable replies and final integration

**Files:** New bot/services/recovery.py, tests/test_recovery.py, migration 0009 if needed; modify conversation handlers/service, speak, middleware and documentation as needed.

**Interfaces:** Persist incoming processing keyed by `(chat_id,message_id)` with owner id, original transcript, saved result and delivery state; retry callback carries record id and verifies owner. Reuse Task 1 shared user lock; keep transactions atomic with Turn/errors/cards/quota.

- [x] Write failing tests for duplicate input, LLM timeout, retry using saved transcript, retry after saved result without new generation/assessment/quota, owner mismatch, two concurrent messages, text fallback and dead TTS timeout.
- [x] Run focused tests to establish RED.
- [x] Implement bounded calls, useful retry button, save transcript before generation, replay persisted reply after delivery failure. Catch voice download/transcription failure with appropriate separate retry behavior. Unknown delivery outcomes avoid automatic duplicate sends; user-requested retry is explicit.
- [x] Reconcile event/memory hooks so retry cannot double-count. Keep photo routing and roleplay side effects compatible.
- [x] Keep optional memory refresh off the primary response delivery path; test ordering with a blocked refresher. Harden outgoing pending-to-sending transition with a conditional DB claim so a stale second session cannot duplicate a slot during a Render rollout. Document safe rollout under the single-process contract; no general multi-replica support.
- [x] Run full Python/JS tests, disposable SQLite migration chain and local functional health endpoint. Validate Render YAML/Docker configuration with available tools. Report external access/credentials separately from passing local checks.
- [x] Commit tested changes; whole-branch independent review and fix concrete regressions before completion.
