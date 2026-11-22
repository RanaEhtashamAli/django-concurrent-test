# Production database guard — design

Date: 2026-11-22
Status: proposed

## Intent and why

`django-concurrent-test` clones databases and drops them again. It currently
has no check that the database it is pointed at is a disposable test database.
The package's deleted test suite expected such a guard
(`validate_database_configuration`, `is_production_database`), but no
implementation ever existed. This fills that gap.

## Goals

- Refuse to run when the database Django will **create and destroy** looks
  production-like.
- Refuse when the configured database name looks production-like, even though
  that database is not itself at risk, because it signals a misaimed run.
- Provide one explicit, documented way to override the refusal.

## Non-goals

- A general-purpose "is this production?" helper for user application code.
- Guarding aliases Django will not create, i.e. those configured with
  `TEST['MIRROR']`.
- Detecting production by anything other than the database name (no host,
  credential, or row-count heuristics).

## Anti-goals

- A refusal with no recourse. A name heuristic has false positives, and a
  guard that cannot be unblocked gets patched out instead of used.
- A guard that only warns. That would leave the gap open.

## Constraints

- Must run **before** `setup_databases()`. Django rewrites
  `connection.settings_dict['NAME']` to `test_<name>` during setup, so the
  configured names are only visible before that point.
- Must run **outside** `run_tests`'s existing `try` block. That block falls
  back to a sequential run on any setup exception, and a sequential run would
  still let Django create and destroy the dangerous database. The guard has to
  propagate, not degrade.
- Name patterns are fixed by the package's prior test suite: `prod_` prefix,
  `production`, `live`, `staging` are production-like; any name containing
  `test` is exempt (so `ci_test`, `dev_test`, `myapp_testing` pass); empty and
  `None` are not production-like.

## Approaches

1. **A new `validate_database_configuration()` in `security.py`, called from
   `run_tests` before `setup_databases()`.** Chosen. It sits with the other
   validators, is independently testable, and runs at the only point where the
   real names are still visible.
2. Fold the check into the existing `validate_environment()`. Rejected:
   `validate_environment` reads environment variables only and is tested as
   such. Mixing database-settings inspection into it muddies both.
3. Check inside `db.py`'s cloners, at clone time. Rejected: far too late.
   Django has already created the test database by then, and will destroy it
   on teardown regardless.

## The how

**`is_production_database(name) -> bool`** in `security.py`. Pure function,
case-insensitive, implements the pattern spec above. The `test` exemption wins
over the production patterns.

**`validate_database_configuration()`** in `security.py`:
- Iterates every alias in `settings.DATABASES`.
- Skips aliases whose `TEST` config sets `MIRROR`, since Django neither
  creates nor destroys those.
- For each remaining alias, checks `TEST['NAME']` first (the database Django
  actually creates and destroys), then `NAME`.
- On a match, raises `SecurityException` whose message contains
  `"Production-like database name"`, and names the alias, the offending value,
  and which setting it came from.
- Honours the override before raising.

**Override:** `DJANGO_TEST_ALLOW_PRODUCTION_DB`, read through the existing
`get_env_bool` helper and registered in `ENV_VARS`. When set, the guard logs a
`logger.warning` naming what it skipped and returns without raising.

**Wiring:** `ConcurrentTestRunner.run_tests` calls
`validate_database_configuration()` immediately after `_is_concurrent_enabled()`
returns true and before the `try` block that owns the sequential fallback, so a
production-like database aborts the run instead of quietly running sequentially.

## Tests

- The name-pattern cases restored from the deleted suite.
- `TEST['NAME']` production-like → refused; `TEST['MIRROR']` alias → ignored.
- Override set → no exception, warning logged.
- Runner level: a production-like database makes `run_tests` raise rather than
  fall back to sequential.

## Left to the builder

Exact log and exception wording beyond the required
`"Production-like database name"` substring.
