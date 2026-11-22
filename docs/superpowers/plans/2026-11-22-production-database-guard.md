# Production Database Guard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `ConcurrentTestRunner` refuse to run when it is pointed at a production-like database, with one explicit environment-variable override.

**Architecture:** Two new functions in `django_concurrent_test/security.py` — a pure name-pattern predicate and a settings walker that raises `SecurityException`. The runner calls the walker before its sequential-fallback `try` block, so a refusal aborts the run instead of silently degrading to a sequential run that would still create and destroy the database.

**Tech Stack:** Python 3.9+, Django >=3.2, pytest + pytest-django. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-11-22-production-database-guard-design.md`

## Global Constraints

- Production-like patterns: `prod_` prefix, `production`, `live`, `staging`.
- Any name containing `test` is exempt, and that exemption wins over the production patterns.
- Empty string and `None` are not production-like.
- Matching is case-insensitive.
- The exception message must contain the substring `Production-like database name`.
- Override variable: `DJANGO_TEST_ALLOW_PRODUCTION_DB`, read via the existing `get_env_bool`.
- Aliases whose `TEST` config sets `MIRROR` are skipped: Django neither creates nor destroys those.
- `TEST['NAME']` is checked before `NAME`.
- The guard must run before `setup_databases()` and outside `run_tests`'s `try` block.
- Existing suite must stay green: `python -m pytest` currently reports 233 passed, 1 skipped.

## Review Focus

Input classes the spec implies but which no task's happy path exercises. Each has its test assigned to the task that owns the code.

- An alias whose `TEST` dict is absent entirely (the common case) must not raise `KeyError` — covered in Task 2.
- `NAME` set to `None` or `''`, which Django allows for SQLite in-memory, must not be treated as production — covered in Task 1.
- A `TEST['MIRROR']` alias whose `NAME` is production-like must be ignored, not refused — covered in Task 2.
- A name that matches both a production pattern and the `test` exemption, e.g. `prod_test`, must resolve to not-production so the exemption is predictable — covered in Task 1.
- `settings.DATABASES` containing several aliases where only a later one offends must still be refused, i.e. the walk cannot stop at the first clean alias — covered in Task 2.

---

### Task 1: `is_production_database` name predicate

**Files:**
- Modify: `django_concurrent_test/security.py` (add function after `get_env_str`, before `validate_environment`)
- Test: `tests/test_security.py` (new class `ProductionDatabaseDetectionTests`)

**Interfaces:**
- Consumes: nothing.
- Produces: `is_production_database(name: Optional[str]) -> bool`

- [ ] **Step 1: Write the failing tests**

```python
class ProductionDatabaseDetectionTests(TestCase):
    """Test production database name detection."""

    def test_prod_prefix(self):
        self.assertTrue(is_production_database('prod_main'))
        self.assertTrue(is_production_database('prod_myapp'))

    def test_production_name(self):
        self.assertTrue(is_production_database('production'))
        self.assertTrue(is_production_database('production_db'))

    def test_live_name(self):
        self.assertTrue(is_production_database('live_main'))
        self.assertTrue(is_production_database('myapp_live'))

    def test_staging_name(self):
        self.assertTrue(is_production_database('staging_main'))
        self.assertTrue(is_production_database('myapp_staging'))

    def test_case_insensitive(self):
        self.assertTrue(is_production_database('PROD_MAIN'))
        self.assertTrue(is_production_database('Production'))

    def test_test_names_are_exempt(self):
        self.assertFalse(is_production_database('test_main'))
        self.assertFalse(is_production_database('dev_test'))
        self.assertFalse(is_production_database('ci_test'))
        self.assertFalse(is_production_database('myapp_test'))
        self.assertFalse(is_production_database('myapp_testing'))

    def test_test_exemption_wins_over_production_pattern(self):
        # Predictability: the exemption is checked first, so a name carrying
        # both signals is treated as a test database.
        self.assertFalse(is_production_database('prod_test'))
        self.assertFalse(is_production_database('test_production'))

    def test_empty_and_none(self):
        self.assertFalse(is_production_database(''))
        self.assertFalse(is_production_database(None))

    def test_ordinary_names(self):
        self.assertFalse(is_production_database('myapp'))
        self.assertFalse(is_production_database('scratch_db'))
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_security.py::ProductionDatabaseDetectionTests -v`
Expected: FAIL at import with `ImportError: cannot import name 'is_production_database'`

- [ ] **Step 3: Implement `is_production_database(name: Optional[str]) -> bool` in `django_concurrent_test/security.py`**

Add `is_production_database` to the `tests/test_security.py` import block from `django_concurrent_test.security` in the same step.

Check the `test` exemption before the production patterns, so the exemption wins. Production patterns: a `prod_` prefix, or `production`, `live`, or `staging` appearing anywhere in the lowercased name.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_security.py::ProductionDatabaseDetectionTests -v`
Expected: PASS (9 tests)

- [ ] **Step 5: Commit**

```bash
git add django_concurrent_test/security.py tests/test_security.py
git commit -m "feat(security): add is_production_database name predicate"
```

---

### Task 2: `validate_database_configuration` settings walker

**Files:**
- Modify: `django_concurrent_test/security.py` (add `ALLOW_PRODUCTION_DB` to `ENV_VARS`; add function after `is_production_database`)
- Test: `tests/test_security.py` (new class `ProductionDatabaseGuardTests`)

**Interfaces:**
- Consumes: `is_production_database(name) -> bool` from Task 1; existing `get_env_bool(key, default) -> bool`; existing `ENV_VARS` dict.
- Produces: `validate_database_configuration() -> None`, raising `SecurityException`.

- [ ] **Step 1: Write the failing tests**

```python
class ProductionDatabaseGuardTests(TestCase):
    """Test the production database guard over settings.DATABASES."""

    def test_test_database_passes(self):
        with override_settings(DATABASES={'default': {'NAME': 'test_main'}}):
            validate_database_configuration()

    def test_missing_test_dict_does_not_raise(self):
        # The common case: no TEST key at all.
        with override_settings(DATABASES={'default': {'NAME': 'myapp_test'}}):
            validate_database_configuration()

    def test_production_name_refused(self):
        with override_settings(DATABASES={'default': {'NAME': 'prod_main'}}):
            with self.assertRaises(SecurityException) as cm:
                validate_database_configuration()
        self.assertIn("Production-like database name", str(cm.exception))

    def test_production_test_name_refused(self):
        # TEST['NAME'] is the database Django actually creates and destroys.
        with override_settings(DATABASES={
            'default': {'NAME': 'test_main', 'TEST': {'NAME': 'production_db'}}
        }):
            with self.assertRaises(SecurityException) as cm:
                validate_database_configuration()
        self.assertIn("Production-like database name", str(cm.exception))
        self.assertIn("production_db", str(cm.exception))

    def test_mirror_alias_is_ignored(self):
        with override_settings(DATABASES={
            'default': {'NAME': 'test_main'},
            'replica': {'NAME': 'prod_replica', 'TEST': {'MIRROR': 'default'}},
        }):
            validate_database_configuration()

    def test_offending_alias_is_named(self):
        with override_settings(DATABASES={
            'default': {'NAME': 'test_main'},
            'analytics': {'NAME': 'live_warehouse'},
        }):
            with self.assertRaises(SecurityException) as cm:
                validate_database_configuration()
        self.assertIn("analytics", str(cm.exception))

    def test_override_allows_production(self):
        with override_settings(DATABASES={'default': {'NAME': 'prod_main'}}):
            with patch.dict(os.environ, {'DJANGO_TEST_ALLOW_PRODUCTION_DB': 'True'}):
                with patch('django_concurrent_test.security.logger') as mock_logger:
                    validate_database_configuration()
        mock_logger.warning.assert_called()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_security.py::ProductionDatabaseGuardTests -v`
Expected: FAIL at import with `ImportError: cannot import name 'validate_database_configuration'`

- [ ] **Step 3: Implement `validate_database_configuration() -> None` in `django_concurrent_test/security.py`**

In this same step: add `from django.conf import settings` to `django_concurrent_test/security.py` (it currently imports only `django.db.connection`, so `settings` is not yet available there), add `'ALLOW_PRODUCTION_DB': 'DJANGO_TEST_ALLOW_PRODUCTION_DB'` to `ENV_VARS`, and add `validate_database_configuration` to the `tests/test_security.py` import block.

Walk every alias in `settings.DATABASES`. Skip an alias when its `TEST` mapping has a truthy `MIRROR`. For each remaining alias collect the candidate names in order — `TEST['NAME']` then `NAME` — and on the first that `is_production_database` accepts, either return after a `logger.warning` naming the alias and value when `get_env_bool(ENV_VARS['ALLOW_PRODUCTION_DB'])` is set, or raise `SecurityException`. The message must contain `Production-like database name`, the alias, the offending value, and which setting it came from. Do not stop the walk at the first clean alias.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_security.py::ProductionDatabaseGuardTests -v`
Expected: PASS (7 tests)

- [ ] **Step 5: Commit**

```bash
git add django_concurrent_test/security.py tests/test_security.py
git commit -m "feat(security): refuse production-like databases, with env override"
```

---

### Task 3: Wire the guard into `run_tests`

**Files:**
- Modify: `django_concurrent_test/runner.py` (`from .security import (...)` block; `run_tests`, between the `_is_concurrent_enabled()` early return and the `try:` that owns the fallback)
- Test: `tests/test_runner.py` (add to `ConcurrentTestRunnerIntegrationTests`)

**Interfaces:**
- Consumes: `validate_database_configuration() -> None` from Task 2.
- Produces: nothing new; changes `ConcurrentTestRunner.run_tests` behaviour.

- [ ] **Step 1: Write the failing tests**

Add to `ConcurrentTestRunnerIntegrationTests` in `tests/test_runner.py`:

```python
    @patch('django_concurrent_test.runner.validate_database_configuration')
    def test_run_tests_checks_database_configuration(self, mock_guard):
        """The guard runs before any database is created."""
        with patch('django_concurrent_test.runner.get_safe_worker_count', return_value=2):
            runner = ConcurrentTestRunner()
            runner.split_suites = MagicMock(return_value=make_tests_from_two_classes())
            runner.setup_databases = MagicMock(return_value=[])
            runner.teardown_databases = MagicMock()
            runner._clone_databases_for_workers = MagicMock(return_value={
                0: ('test_worker_0', MagicMock()),
                1: ('test_worker_1', MagicMock()),
            })
            runner._teardown_databases = MagicMock()
            runner._run_concurrent_tests = MagicMock(return_value=0)

            runner.run_tests(['app1'])

        mock_guard.assert_called_once()

    @patch('django_concurrent_test.runner.validate_database_configuration')
    def test_run_tests_production_database_aborts(self, mock_guard):
        """A production-like database aborts rather than running sequentially.

        Falling back would still let Django create and destroy that database,
        so the refusal must propagate out of run_tests.
        """
        mock_guard.side_effect = SecurityException("Production-like database name 'prod_main'")

        with patch('django_concurrent_test.runner.get_safe_worker_count', return_value=2):
            runner = ConcurrentTestRunner()
            runner.split_suites = MagicMock(return_value=make_tests_from_two_classes())

            with patch.object(runner, '_fallback_to_sequential') as mock_fallback:
                with self.assertRaises(SecurityException):
                    runner.run_tests(['app1'])

                mock_fallback.assert_not_called()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_runner.py::ConcurrentTestRunnerIntegrationTests -k database_configuration -v` and `... -k production_database_aborts -v`
Expected: FAIL — `AttributeError: <module 'django_concurrent_test.runner'> does not have the attribute 'validate_database_configuration'`

- [ ] **Step 3: Call the guard in `ConcurrentTestRunner.run_tests`**

Add `validate_database_configuration` to the `from .security import (...)` block in `django_concurrent_test/runner.py`.

Call it after the `_is_concurrent_enabled()` early return and before the `try:` that owns the sequential fallback, so the refusal propagates. Add a comment recording why it sits outside that block.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_runner.py -v`
Expected: PASS, no regressions in that file

- [ ] **Step 5: Run the whole suite**

Run: `python -m pytest`
Expected: PASS — 251 passed, 1 skipped (233 existing + 18 new: 9 in Task 1, 7 in Task 2, 2 here); no failures

- [ ] **Step 6: Commit**

```bash
git add django_concurrent_test/runner.py tests/test_runner.py
git commit -m "feat(runner): abort the run when aimed at a production-like database"
```

---

### Task 4: Document the guard and its override

**Files:**
- Modify: `README.md` (environment-variable documentation and a safety note)

**Interfaces:**
- Consumes: the behaviour built in Tasks 1-3.
- Produces: nothing code-facing.

- [ ] **Step 1: Document `DJANGO_TEST_ALLOW_PRODUCTION_DB` in `README.md`**

Record, next to the other `DJANGO_TEST_*` variables: that the runner refuses to start when any configured `NAME` or `TEST['NAME']` looks production-like (`prod_`, `production`, `live`, `staging`, unless the name contains `test`); that `TEST['MIRROR']` aliases are exempt; and that `DJANGO_TEST_ALLOW_PRODUCTION_DB=True` overrides the refusal.

- [ ] **Step 2: Verify the documented behaviour matches the code**

Run: `python -m pytest tests/test_security.py -v`
Expected: PASS — confirms the patterns and override named in the README

- [ ] **Step 3: Commit**

```bash
git add README.md
git commit -m "docs: document the production database guard and its override"
```
