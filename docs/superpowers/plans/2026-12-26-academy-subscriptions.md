# Academy Subscriptions Implementation Plan

> **For agentic workers:** execution runs as a multi-agent Workflow: a bot implementer and a backend implementer work in parallel, then a tester per repo, then a cross-repo approver, then a fix loop. Frontend tasks (F*) go to peer session `frontend-a6`. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Ship real academy subscriptions (dates, price from a catalog, payment confirmation, extend/freeze with per-manager permission, history), student comments with attachments, trainers catalog, student archive/delete and academy client edits.

**Architecture:** The data and logic live in the bot's Postgres and Flask (new repo module + new blueprint). The FastAPI backend is a thin authenticated proxy. It enforces roles and the per-account permission, and it injects `actor` from the JWT. The bot's routes mirror the backend's paths 1:1.

**Tech Stack:** bot — Flask, psycopg2, raw SQL migrations, APScheduler, pytest on a disposable Postgres. backend — FastAPI, SQLAlchemy async, Alembic, httpx, pytest, mypy strict.

**Spec:** `docs/superpowers/specs/2026-12-26-academy-subscriptions-design.md` (approved 2026-12-26). Read it in full; this plan does not repeat its rules.

## Global Constraints

- **Branches.**
  - bot: `feat/academy-subscriptions`, cut from `feat/booking-buttons` (that branch runs in production).
  - backend: `feat/academy-subscriptions`, cut from `main`.
- **Never** deploy, push to prod, or touch the server `dopsy`. Do not push branches either: the orchestrator pushes.
- Money is integer tenge. Subscription dates are `date` in Asia/Almaty. `sport`/`group_type` values are `football` | `boxing`.
- Error body: `{"ok": false, "code": "<CODE>", "message": "..."}`. Success body: `{"ok": true, "data": {...}}`. Codes used:
  - `INVALID` 400 / `VALIDATION` 422
  - `NOT_FOUND` 404
  - `SUBSCRIPTION_OVERLAP` 409
  - `STUDENT_HAS_PAYMENTS` 409
  - `PHONE_TAKEN` 409
  - `FORBIDDEN` 403
- The frontend never sends `actor`. The backend always injects `actor: {"email", "name"}`; `name` is the account's `username`. With an API key, the actor is `{"email": "service", "name": "API key"}`.
- Comments and subscription events are append-only. No update or delete endpoints for them.
- Do not break the existing endpoints or bot chat flows. The legacy `PATCH …/subscribed` stays as it is.
- Bot tests use a disposable Postgres:
  - start it with `docker run -d --name dopshy_test_pg -e POSTGRES_USER=dopshy -e POSTGRES_PASSWORD=changeme -e POSTGRES_DB=dopshy_test -p 55432:5432 postgres:16`;
  - run tests with `POSTGRES_DSN=postgresql://dopshy:changeme@localhost:55432/dopshy_test poetry run pytest`;
  - never point tests at `my_db`.
- Backend gates: from `backend/backend`, run `pytest`, `mypy src`, `black --check src tests`, `isort --check src tests`.

## Review Focus

1. **Day-one regression.** Current subscribers have no subscription rows. After a recompute, the daily job and a list read, their `subscribed` must stay `true`.
   - Test: `test_recompute_leaves_students_without_subscriptions_untouched` (B3).
2. **Month-end arithmetic.** A start of 31.01 with 1 month must give 28.02 (29.02 in a leap year), not crash or roll into March.
   - Test: `test_end_date_clamps_to_month_end` (B3).
3. **Freeze then extend while frozen, then unfreeze.** Both shifts apply exactly once.
   - Test: `test_extend_while_frozen_then_unfreeze` (B3).
4. **Phone formats.** A phone change to `87011234567` must hit `PHONE_TAKEN` when `+77011234567` already exists.
   - Test: `test_phone_change_detects_taken_in_other_format` (B7).
5. **Manager crafts a price.** A manager's `POST /subscriptions` with `custom_discount_amount` must be rejected (403), and any `final_price` or `base_price` in the body must be ignored.
   - Tests: `test_manager_custom_discount_forbidden` (K3), `test_client_price_fields_ignored` (B3).

---

## Bot tasks (repo `bot`)

**New files:**
- `migrations/070_academy_subscriptions.sql`
- `integrations/repo/academy_subscription_repo.py` (all new SQL)
- `integrations/academy_attachments.py` (file store)
- `blueprints/academy_subscription_api.py` (all new routes)

**Register in `app.py`:** the blueprint, with the same `before_request(_authenticate)` as `academy_api`, plus one scheduler job.

**Tests:** `tests/test_academy_subscriptions.py`, `tests/test_academy_comments_archive_clients.py`.

The bot routes are the backend paths below, prefixed with `/api/<sport>`. JSON bodies also carry `actor`.

### Task B1: Migration 070

**Files:** Create `migrations/070_academy_subscriptions.sql`.

- [ ] Create the tables `academy_trainers`, `academy_subscription_types`, `academy_discount_types`, `academy_subscriptions`, `academy_subscription_events`, `academy_student_comments` and `academy_client_changes`, with the columns and constraints from spec §4. Add:
  - `CHECK (end_date >= start_date)`;
  - `CHECK (status IN ('pending_payment','active','frozen','cancelled'))`;
  - `CHECK (payment_method IN ('kaspi_terminal','kaspi_remote','cash'))`;
  - FK `user_id … ON DELETE CASCADE`;
  - an index on `(user_id, status)`.
- [ ] `ALTER academy_users ADD archived_at timestamptz, archived_by_email text, parent_name text`.
- [ ] `ALTER academy_groups ADD trainer_id int REFERENCES academy_trainers(id), assistant_trainer_id int REFERENCES academy_trainers(id)`.
- [ ] Seed `academy_subscription_types` and `academy_discount_types` with the exact rows from spec §4.1.
  - FS types: `1 месяц` 1 mo 28000; `2 раза в неделю` 1 mo 23000; `3 месяца` 3 mo 75000, perks `форма в подарок`.
  - Box child (`audience='child'`, 1 mo): `Топтық` 30000, `Шағын топ` 40000, `Жеке` 50000.
  - Box adult (1 mo): the same names at 40000 / 50000 / 60000.
  - FS discounts: `Второй ребёнок` 5000, `Многодетная семья` 3000.
  - Make the seed idempotent with `WHERE NOT EXISTS`.
- [ ] Verify: run `poetry run python scripts/migrate.py` twice against the test DB; there are no errors and the seeds are not duplicated.
- [ ] Commit `feat(academy): migration for subscriptions, catalogs, comments`.

### Task B2: Catalogs (trainers, subscription types, discount types) + group trainer

**Interfaces — produces:**
- `list_trainers(sport) -> list[dict]`, `create_trainer(...)`, `update_trainer(id, **fields)`;
- the same trio for `subscription_types` and `discount_types`;
- routes `GET/POST /trainers`, `PATCH /trainers/<id>`, and the same for `/subscription-types` and `/discount-types`.

- [ ] Tests:
  - `test_create_and_list_trainer_scoped_by_sport`
  - `test_group_trainer_id_copies_full_name_into_trainer_text`: create a group with `trainer_id`; `academy_groups.trainer == trainer.full_name`; a rename via `PATCH /trainers/<id>` updates the text on its groups.
  - `test_group_rejects_inactive_or_foreign_trainer` (422)
  - `test_groups_filter_by_trainer_id`
- [ ] Implement:
  - extend group create and update in `academy_api.py` to accept `trainer_id` / `assistant_trainer_id`;
  - group serialization returns `trainer: {id, full_name} | null` and `assistant_trainer`, and keeps the old string under `trainer_name`. ⚠ The frontend reads `trainer` today as a string. Make it an object and tell the orchestrator; F-tasks adapt.
  - `GET /groups?trainer_id=`.
- [ ] Run the tests (they pass). Commit.

### Task B3: Subscriptions core

**Interfaces — produces** (in `academy_subscription_repo.py`):
- `add_months(d: date, months: int) -> date`: clamps to month end.
- `quote(sport, type_id, discount_type_id, start_date, custom_discount_amount=None) -> dict`: returns `{base_price, discount_amount, final_price, end_date}`.
- `create_subscription(sport, student_id, group_id, type_id, start_date, payment_method, actor, discount_type_id=None, custom_discount_amount=None, custom_discount_reason=None, end_date=None, comment=None) -> dict`. Reassigns `assigned_group_id` when it differs (spec §5.1 p.7) and stores the comment through B5's `add_comment`.
- `list_student_subscriptions(student_id) -> list[dict]`: each with `events`.
- `list_subscriptions(sport, status) -> list[dict]`
- `confirm_payment(id, actor)`, `cancel(id, reason, actor)`, `extend(id, days, reason, actor)`, `freeze(id, reason, actor)`, `unfreeze(id, reason, actor)`.
- `recompute_subscribed(user_id=None)`
- `current_subscription(user_id) -> dict | None`: returns `{id, status, display_state, start_date, end_date, final_price}`.

`display_state` takes one of these values:
- `pending_payment`, `frozen`, `cancelled` as stored;
- `expired` when the status is `active` and `end_date < today`;
- `expiring` when the status is `active` and `0 <= end_date - today <= 3`;
- `active` otherwise.

Use one `today()` helper (Asia/Almaty) that tests can monkeypatch.

- [ ] Tests:
  - `test_quote_fs_one_month_28000`
  - `test_quote_box_child_group_30000`
  - `test_quote_with_discount_shows_base_discount_final` (28000/5000/23000)
  - `test_end_date_auto_one_month` (2027-01-10 gives 2027-02-10)
  - `test_end_date_clamps_to_month_end` (2027-01-31 gives 2027-02-28; 2028-01-31 gives 2028-02-29)
  - `test_create_starts_pending_payment_and_logs_created`
  - `test_price_snapshot_survives_catalog_change`
  - `test_client_price_fields_ignored`
  - `test_overlap_rejected_409`
  - `test_create_reassigns_group`
  - `test_confirm_payment_activates_and_sets_subscribed`
  - `test_extend_two_days` (end 2027-01-31 with +2 gives 2027-02-02; the event has days=2, the reason, old and new end)
  - `test_extend_requires_reason` (422)
  - `test_freeze_unfreeze_adds_frozen_days` (frozen_since 2027-01-01, unfreeze on 2027-01-05 adds 4 days)
  - `test_extend_while_frozen_then_unfreeze`
  - `test_cancel_requires_reason`
  - `test_recompute_leaves_students_without_subscriptions_untouched`
  - `test_recompute_expired_sets_false_on_user_and_trials`
  - `test_display_state_expiring_and_expired`
- [ ] Implement the repo functions and the routes (`POST /subscriptions/quote`, `POST /subscriptions`, `GET /students/<id>/subscriptions`, `GET /subscriptions?status=`, `POST /subscriptions/<id>/confirm-payment|cancel|extend|freeze|unfreeze`). Requirements:
  - extend `days` must be 1..90;
  - the reason must be 1..500 characters;
  - the bot does **not** check roles or permissions (the backend does);
  - the bot does accept `custom_discount_amount` only when the body carries `actor_is_admin: true`, which the backend sets.
- [ ] `GET /api/<sport>/students` adds `current_subscription`, `parent_name`, `child_birth_date` and `archived_at` to each student, and accepts `?archived=true|false` (default false).
- [ ] Add a scheduler job in `app.py` that calls `recompute_subscribed()` daily at 00:10 Asia/Almaty.
- [ ] Run the tests (they pass). Commit.

### Task B4: Trial → student

- [ ] Test `test_trial_to_student_finds_or_creates_without_subscribing`: the endpoint returns `{student_id}`, and `subscribed` is unchanged on both the user and the trial.
- [ ] Implement `POST /trials/<id>/student`. Refactor the match/create part out of `academy_repo.update_trial_subscribed` into `find_or_create_user_for_trial(trial_id) -> int` and reuse it there. Commit.

### Task B5: Comments + attachments

**Interfaces — produces:**
- `add_comment(user_id, text, actor, attachment=None) -> dict`, where `attachment` is `{name, mime, base64}`;
- `list_comments(user_id) -> list[dict]`, newest first;
- `get_attachment(comment_id) -> tuple[bytes, mime, name] | None`.
- `integrations/academy_attachments.py`: `save(data: bytes) -> str` and `load(path) -> bytes`, under `data/academy_attachments/<uuid4>`, with the base dir from env `ACADEMY_ATTACHMENTS_DIR`.

- [ ] Tests:
  - `test_comment_has_author_and_time`
  - `test_comment_with_jpeg_attachment_roundtrip`
  - `test_attachment_rejects_bad_mime_and_over_5mb` (422)
  - `test_no_comment_update_or_delete_routes`: PATCH and DELETE give 405 or 404.
- [ ] Implement:
  - allowed mime types are `image/jpeg`, `image/png`, `image/webp` and `application/pdf`; sniff the magic bytes, do not trust the declared mime;
  - text is 1..2000 characters;
  - routes `GET/POST /students/<id>/comments` and `GET /comments/<id>/attachment` (raw bytes plus `Content-Type` and `Content-Disposition`).
- [ ] Commit.

### Task B6: Archive / restore / delete

- [ ] Tests:
  - `test_archive_hides_from_list_and_restore_keeps_history`
  - `test_archived_list_only_archived`
  - `test_manager_delete_blocked_by_confirmed_payment_subscription` (409)
  - `test_manager_delete_blocked_by_confirmed_academy_payment_match`: the match is on phone variants, child_name and group_type.
  - `test_admin_delete_cascades_and_removes_attachment_files`
  - `test_delete_nulls_trial_user_id`
- [ ] Implement `POST /students/<id>/archive|restore` and `DELETE /students/<id>`. The payment checks are skipped when the body has `actor_is_admin: true`. Commit.

### Task B7: Academy clients

- [ ] Tests:
  - `test_phone_change_cascades_users_trials_payments_customers`
  - `test_phone_change_detects_taken_in_other_format` (409 `PHONE_TAKEN`, nothing changed)
  - `test_phone_change_taken_in_customers_globally` (409)
  - `test_parent_name_change_applies_to_all_children_with_phone`
  - `test_client_changes_audited_per_field`
  - `test_student_patch_birth_date_recomputes_birth_year`
- [ ] Implement `PATCH /clients/<phone>` with `{parent_name?, new_phone?}` in one transaction, and extend the existing `PATCH /students/<id>` with `parent_name` and `child_birth_date` (both audited). Commit.

---

## Backend tasks (repo `backend/backend`)

### Task K1: Per-account permission

**Files:**
- Alembic revision `src/repository/migrations/versions/2026_12_26_1000-<rev>_account_permissions.py` (down_revision `e5c3a9b71d24`)
- `src/models/db/account.py`
- `src/models/schemas/account.py`
- `src/services/account.py`
- `src/api/routes/account.py`

**Interfaces — produces:**
- `Account.can_manage_subscription_terms: bool` (default false, NOT NULL);
- `AccountWithToken.permissions: AccountPermissions`, where `AccountPermissions` has `can_manage_subscription_terms: bool` (JSON is camelCase through the alias generator: `permissions.canManageSubscriptionTerms`);
- `GET /api/accounts/me` returns the same shape as `authorized_account`;
- `PATCH /api/accounts/{id}/permissions` with `{can_manage_subscription_terms}`, ADMIN only.

Steps:
- [ ] Tests:
  - `test_login_response_includes_permissions`
  - `test_me_endpoint`
  - `test_admin_toggles_permission`
  - `test_manager_cannot_toggle_permission` (403)
- [ ] Implement. Commit.

### Task K2: Proxy plumbing

**Files:** `src/services/academy.py`.

**Interfaces — produces:**
- `AcademyService.proxy(method, path, *, json=None, params=None) -> tuple[int, Any]`: the existing `_request` made public.
- `AcademyService.proxy_bytes(path) -> tuple[int, bytes, dict[str, str]]`: non-JSON response; passes `Content-Type` and `Content-Disposition` through.
- `actor_from(account: Account | None) -> dict`
- `with_actor(body: dict, account) -> dict`: adds `actor` and `actor_is_admin` (true for ADMIN and SUPER_ADMIN) and **drops** any client-sent `actor` or `actor_is_admin`.

Steps:
- [ ] Tests: `test_with_actor_overrides_client_supplied_actor`, `test_proxy_bytes_passes_content_type`. Implement. Commit.

### Task K3: Routes

**Files:**
- `src/api/routes/academy_subscriptions.py`: `build_router(sport: Literal["football","boxing"]) -> APIRouter` with prefix `/{sport}`;
- register it twice in `src/api/endpoints.py`;
- `src/api/dependencies/auth.py`: add `require_admin_jwt()` and `require_subscription_terms(sport)`.

`require_admin_jwt()` accepts ADMIN and SUPER_ADMIN, JWT only.

`require_subscription_terms(sport)`:
- ADMIN and SUPER_ADMIN pass;
- the sport's manager role passes only if `can_manage_subscription_terms`;
- an API key is rejected.

All spec §6 rows, with roles exactly as in the table:
- the base role set per sport is ADMIN plus `FOOTBALL_MANAGER` or `BOXING_MANAGER`, through `require_roles_or_manager_api_key`;
- admin-only rows use `require_admin_jwt`;
- extend, freeze and unfreeze use `require_subscription_terms`;
- `POST /subscriptions` with `custom_discount_amount` from a non-admin gives 403 `FORBIDDEN`.

Also:
- the attachment route uses `proxy_bytes`;
- `list_students_by_type` (in `academy_type.py`) keeps today's fields and merges `current_subscription`, `parent_name`, `child_birth_date` and `archived_at` by student id from bot `GET /api/{sport}/students?archived=`;
- it filters out archived students by default, and with `archived=true` returns only archived students (normalized from the bot rows when they are not in the group aggregation).

Steps:
- [ ] Tests (one module `tests/unit_tests/test_academy_subscriptions_routes.py`, bot mocked with respx or monkeypatch, following the existing route tests):
  - `test_football_manager_can_create_subscription`
  - `test_boxing_manager_forbidden_on_football` (403)
  - `test_confirm_payment_admin_only_and_rejects_api_key`
  - `test_extend_forbidden_without_permission`
  - `test_extend_allowed_with_permission`
  - `test_manager_custom_discount_forbidden`
  - `test_actor_injected_from_jwt`
  - `test_students_list_hides_archived_and_merges_subscription`
  - `test_attachment_streams_bytes`
- [ ] Implement. `mypy src` is clean. Commit.

---

## Frontend tasks (peer session `frontend-a6`, repo `frontend`)

These are sent as messages. Contract: spec §6–§7.

| Task | What |
|---|---|
| F1 | Types and services: `src/services/academy.ts` gets subscriptions, catalogs, trainers, comments, archive, clients, accounts/me and permissions. Read `permissions.canManageSubscriptionTerms` from the login response or `/accounts/me` and store it with the user |
| F2 | «Оформить абонемент» modal (spec §7: field order, live `quote`, summary, per-field errors). Opened from the students row and the trials page (via `POST /trials/{id}/student`) |
| F3 | Students list: «Абонемент до» column, status chip, colours (expired red, expiring amber), «Архив» toggle, row actions with permission gating, delete confirm. Student card: subscription history with events, comments feed with attachment upload and view |
| F4 | Groups: trainer and assistant selects (trainer required), filter by trainer. Remove «Форма готова под будущую ручку создания» and verify that creation saves. Adapt to `trainer` as an object |
| F5 | Admin: «Ожидают подтверждения оплаты» queue (confirm/cancel); catalogs for subscription types, discounts and trainers; Staff page toggle «Может продлевать и замораживать абонементы» for academy managers |
| F6 | Academy client base: edit parent name, phone, child name and birth date; show the `PHONE_TAKEN` warning; delete per the rules |
