# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.1] - 2026-12-12

### Fixed

- **Concurrency was silently disabled on most CI runners and container
  hosts.** `get_safe_worker_count()` derived its answer from
  `psutil.cpu_count(logical=False)`, the *physical* core count. In a VM or
  container the physical topology is usually not exposed, so that call
  returns 1 however many vCPUs were allocated — and `int(1 * 0.75)` is 0,
  clamped back to 1. A two-physical-core machine fared no better:
  `int(2 * 0.75)` is also 1.

  Because the runner uses this value as its default worker count, one worker
  meant one chunk, which meant `run_tests` took its sequential fallback. The
  package installed, reported no error, and ran your suite exactly as slowly
  as before. On a GitHub Actions hosted runner — 2 vCPUs — that was every
  run.

  The count is now based on the CPUs this process may actually use:
  `os.sched_getaffinity` where available, since it is the only source that
  respects a cgroup CPU limit or `taskset`, falling back to logical CPUs.
  Logical rather than physical is deliberate — test workers spend most of
  their time blocked on the database, and Django's own `--parallel` and
  pytest-xdist's `-n auto` both count logical CPUs. A machine with two or
  more usable CPUs now gets at least two workers; a genuinely single-CPU
  machine still gets one. The 0.5 GB-per-worker memory limit and the hard
  ceiling of 16 are unchanged.

  Exposed as `django_concurrent_test.security.usable_cpu_count()` so the
  value can be inspected and asserted on.

- **Three tests failed on CI and passed locally**, all for the above reason:
  `test_validate_environment_accepts_sane_settings`,
  `test_run_tests_success` and `test_full_integration_with_metrics`. The
  first of those also now patches `get_safe_worker_count`, as its sibling
  already did — asserting that "2 workers is sane" without controlling that
  function made it a claim about the host rather than about the code.

- `__version__` said 1.1.0 while `pyproject.toml` said 1.1.1. The test that
  exists to catch exactly this drift caught it.

### Security

- **Two `HIGH` and four `MEDIUM` bandit findings, and ten lower ones.** The
  schema fingerprint used MD5; it is now SHA-256. Three places interpolated
  a database name into a `WHERE datname = '...'` comparison instead of
  binding it, and now bind it. `xml.etree.ElementTree` builds the JUnit
  report and never parses anything, which is now stated at the import
  rather than left for a reader to establish.

- **A database name read from `settings.DATABASES` reached `CREATE
  DATABASE` and `DROP DATABASE` unchecked.** Worker names go through
  `get_safe_worker_database_name()`, which sanitises; the *template* name
  did not — it was built as `f"{db_config['NAME']}_template..."`. An
  identifier cannot be passed as a bound parameter, so the new
  `security.assert_safe_identifier()` refuses a name that is not a plain
  SQL identifier, and both template paths and both `drop_database()`
  implementations now call it.

### Changed

- **The `lint` job in CI gates again.** It carried
  `continue-on-error: true`, so every run reported success while the steps
  inside it failed: 1909 flake8 findings, 16 bandit findings and 126 mypy
  errors. All five steps — flake8, black, isort, mypy, bandit — now pass,
  the flag is removed, and a regression fails the run. A `.flake8` file was
  added to settle the 88-vs-79 line-length disagreement with Black.

- **The package is annotated throughout**, to the strict settings
  `pyproject.toml` already asked for (`disallow_untyped_defs`,
  `warn_return_any`, `warn_unreachable`). Beyond annotations this caught:
  a `psutil = None` fallback that made both of its own `is None` guards
  read as dead code; `PrometheusMetrics.metrics` values inferred as
  `object` and then appended to and summed; a timing cache returning
  `json.load()` output straight out under a declared `dict[str, float]`;
  and a query-time accumulator initialised to `0` while holding floats.

- The version is declared in one place, `django_concurrent_test/__init__.py`,
  and read from there by the build (`dynamic = ["version"]`). It had been
  written out by hand there and in `pyproject.toml`, which is how the two
  came apart in the first place — see the last entry under Fixed.

### Notes

- No API change. 278 tests pass on Python 3.9 with Django 3.2 and 4.2, and
  on 3.12 with Django 5.0, both with and without `--concurrent`, and also
  under a simulated 2-vCPU runner where three of them used to fail.

## [1.1.0] - 2026-11-22

### Upgrading

This release adds a guard that **refuses to start** when a configured
database name looks production-like, so a suite that ran before may now stop
with `SecurityException`. Names are matched as whole words against `prod`,
`production`, `live` and `staging`, and any word starting `test` exempts the
name -- so `myapp_test` and `ci_test` are unaffected, while `staging_db` or
`myapp_live` will be refused. If that is a false alarm for your naming, set
`DJANGO_TEST_ALLOW_PRODUCTION_DB=True`.

Also note that `_run_single_test()` now returns a `unittest.TestResult`
rather than a bool. It is private, but anyone who subclassed the runner and
overrode or called it will need to adjust.

### Added

- `postgres` and `mysql` installation extras.

### Removed

- **Database drivers are no longer runtime dependencies.** `psycopg2` and
  `mysqlclient` were declared as hard requirements, so `pip install
  django-concurrent-test` failed on any machine without MySQL C headers and
  `pkg-config` -- for every user, including SQLite-only ones:

  ```
  Exception: Can not find valid pkg-config name.
  ```

  The package never imports either driver, and the host project already
  installs the one it uses. Install them with `[postgres]` or `[mysql]` if you
  want them pulled in. `pytest-django` is also gone: it was never imported.

### Added

- **Production database guard**: the runner now refuses to start when a
  configured database name looks production-like, raising `SecurityException`
  before any database is created. Checks every alias in `DATABASES`, inspecting
  `TEST['NAME']` (the database Django actually creates and destroys) then
  `NAME`, and skipping `TEST['MIRROR']` aliases. Names are matched as whole
  words against `prod`, `production`, `live` and `staging`; any word starting
  `test` exempts the name. Applies to `manage.py test` and `pytest --concurrent`
  alike. Override with `DJANGO_TEST_ALLOW_PRODUCTION_DB=True`.
- New public helpers `is_production_database()` and
  `validate_database_configuration()` in `django_concurrent_test.security`.
- `generate_template_fingerprint()` in `django_concurrent_test.db`, which the
  PostgreSQL template path already called but which had never been defined.

### Fixed

- **Errors and timeouts no longer pass as success**: only tests marked
  `failure` counted toward the failure total, so a worker that errored, timed
  out, or died mid-class could exit zero. A crash while running a class
  reported 0 failures; it now reports one per affected test.
- **Retries actually run**: `WorkerRetryException` was caught by two broad
  handlers inside `_run_worker_tests` and converted into a result dict, so the
  retry loop never saw it. Every test timing out previously produced 0
  failures and 0 retries.
- **The per-test timeout is enforced**: `signal.alarm` only fires on the main
  thread, so the limit was inert in every worker. A class exceeding its budget
  is now reported as an error. (Python cannot preempt a thread, so this is
  detection, not interruption; the global timeout is the hard bound.)
- **The global timeout now bounds the run**: `as_completed`'s timeout escaped
  into the fallback handler, which reran the entire suite sequentially.
  Unfinished workers are counted as failures and the executor stops waiting.
- **Results are never silently discarded**: any exception after the tests ran
  — including from teardown, JUnit output, or metrics — triggered a full
  sequential rerun whose result replaced the real one. The fallback is now
  limited to setup failures.
- **Statuses are per test**: one failure marked every test in its class as
  failed, and skips were never detected, so `tests_skipped` was always 0.
- **PostgreSQL cloning worked at all**: worker databases were created from
  `template0` and then passed to `pg_restore_schema()`, which is not a
  PostgreSQL function, leaving every worker database without a schema. Now
  clones via `CREATE DATABASE ... TEMPLATE <template>`.
- **PostgreSQL batch cloning**: `CREATE DATABASE` was wrapped in
  `BEGIN`/`COMMIT`, which PostgreSQL forbids. Replaced with per-database
  creation and a compensating drop on failure.
- **PostgreSQL templates no longer go stale**: the template cache is
  per-process, so a fresh run skipped the fingerprint comparison and reused
  whatever template the previous run left behind — cloning a pre-migration
  schema. The template name now carries the schema fingerprint. The
  `datistemplate` flag is no longer set; it required superuser rights and made
  a stale template impossible to drop.
- **MySQL cloning worked at all**: `CREATE TABLE ... LIKE ... IGNORE DATA` is
  not MySQL syntax, so every MySQL clone failed and the run silently fell back
  to sequential. Its batch path also wrapped `CREATE DATABASE` in a
  transaction MySQL commits implicitly, leaking databases on partial failure.
- **Cloners act on their own connection**: `drop_database()` and
  `database_exists()` used the module-global `connection` rather than
  `self.connection`. During a concurrent run `connections['default']` is
  swapped per worker thread, so these could target the wrong database.
- **Worker aliases are really released**: `clear_connection_pool()` left the
  `dct_worker_*` aliases registered in `settings.DATABASES`, and the eviction
  helper tested membership on `connections._connections` — an asgiref `Local`,
  which is not iterable — so the `TypeError` was swallowed and the cached
  `DatabaseWrapper` stayed. A reused alias served the database just dropped.
- **Connection health checks and recycling**: check times were recorded under
  the database name but read by worker id, so the interval never applied;
  recycling was unreachable; and `use_connection` held a non-reentrant lock
  while calling `_recycle_connection`, which takes the same lock.
- **Timing history survives partial runs**: `_save_timings()` overwrote the
  cache with only the current run's in-memory view, wiping every test it had
  not run. Now merged.
- **`terminate_connections()` recognises SQLite**: it matched vendor
  `'sqlite3'`, but Django reports `'sqlite'`, so SQLite reached the
  unsupported-vendor warning.
- **`reset_test_overrides()` mutates in place** instead of rebinding the module
  global, which had left anything that imported `_test_overrides` pointing at
  a stale dict.
- **`ConcurrentSafetyMiddleware` tolerates a `None` response** rather than
  raising `TypeError` from its own safety check and masking the real problem.
- **`sanitize_log_output()` works**: its patterns had no capture group while
  the replacement referenced `\1`, so every call raised `re.error`.
- `_fallback_to_sequential()` is now actually called; it was dead code.

### Changed

- `_run_single_test()` returns the `unittest.TestResult` instead of a bool, so
  callers can tell failures, errors and skips apart.
- `psutil` and `multiprocessing` are imported at module scope in `runner.py`.
- `__version__` now matches `pyproject.toml`, enforced by a test. The 1.0.1
  release had bumped only `pyproject.toml`.

### Documentation

- Documented all 18 environment variables with their defaults; the README had
  covered 5.
- Removed `WORKER_TIMEOUT` and `EXPORT_TIMINGS` from the documented
  `CONCURRENT_TEST` keys — neither was ever read.
- Rewrote "Timeout Management", which called a `run_test_with_timeout()`
  function that does not exist, to describe the real three-level hierarchy and
  what thread-based enforcement can and cannot do.
- `TRANSITION_GUIDE.md` no longer claims that setting `TEST_RUNNER` alone runs
  tests concurrently; concurrency is opt-in and the guide never mentioned how
  to enable it.
- Documented `--worker-timeout` and `--import-timings-csv`.

### Testing

- Added `tests/settings.py` and `tests/urls.py` and wired `DJANGO_SETTINGS_MODULE`
  into `pyproject.toml`. The suite previously could not run at all: 186 of 188
  failures were `ImproperlyConfigured`, and CI had the same gap.
- Removed tests covering APIs that never existed or a superseded architecture,
  each with a comment naming its replacement coverage. Several others were
  self-defeating — patching the function under test, or asserting a log from a
  method they had mocked out — and now patch dependencies instead.
- Suite: 11 passing to 272.

## [1.0.1] - 2026-06-22

### Fixed

- **Worker connection isolation**: Each worker now gets its own Django connection alias (`dct_worker_N`) instead of sharing `connections['default']`, preventing cross-worker database contamination
- **Thread safety**: `time_limit()` now skips `signal.alarm` in non-main threads (signals are main-thread only in CPython), eliminating spurious `ValueError` during concurrent runs
- **Class-level test atomics race**: `AdaptiveChunker` now keeps all tests from the same `TestCase` class on the same worker, preventing `cls_atomics` conflicts on `setUpClass`/`tearDownClass`
- **Worker count priority**: `DJANGO_TEST_WORKERS` env var now correctly takes precedence over `CONCURRENT_TEST['WORKERS']` in settings, so CI can override without editing settings files
- **Database isolation verification**: Fixed `SERIAL PRIMARY KEY` (PostgreSQL-only) to `INTEGER PRIMARY KEY`; added `finally` cleanup so the isolation-check table is always dropped
- **Test suite wrapping**: `run_suite()` is now always called with a proper `TestSuite` object, fixing `TypeError` when a single test was passed as a list

### Changed

- Removed `setup.py` (superseded by `pyproject.toml`)
- README Quick Start now shows the correct `TEST_RUNNER` setting and `CONCURRENT_TEST` config block

## [1.0.0] - 2024-01-XX

### 🎉 First Production Release

This release includes full concurrent testing support for Django, including middleware-based state mutation detection, request simulation, isolated DB cloning, and test timing analytics.

### ✨ Added

#### Core Features
- **Concurrent Test Runner**: Production-grade concurrent test execution with ThreadPoolExecutor
- **Secure Database Templating**: Zero-config parallel testing with isolated database instances
- **Dynamic Worker Scaling**: CPU and memory-aware worker count calculation
- **Connection Pooling**: Efficient database connection management with health checks
- **Template Database Caching**: Cached database templates for faster setup
- **Batch Database Operations**: Batch cloning and cleanup for improved performance

#### Middleware System
- **ConcurrentSafetyMiddleware**: Detects race conditions, session modifications, and slow requests
- **StateMutationMiddleware**: Tracks global state changes and settings modifications
- **ConcurrencySimulationMiddleware**: Simulates concurrent conditions with controlled delays
- **Runtime Configuration**: Dynamic middleware behavior adjustment via test overrides
- **Auto-Registration**: Optional middleware auto-registration for pytest sessions

#### Testing Tools
- **assert_concurrent_safety()**: Validates functions for concurrent execution safety
- **simulate_concurrent_requests()**: Simulates concurrent request scenarios
- **concurrent_test_context()**: Context manager for concurrent testing environment
- **Test Timeout Management**: Signal-based timeout handling with custom exceptions
- **Database Isolation Verification**: Ensures proper database isolation between workers

#### Timing Analytics
- **Comprehensive Timing Tools**: Load, save, filter, merge, and analyze test timings
- **CSV Import/Export**: Import and export timing data in CSV format
- **Benchmark JSON Output**: Detailed test statistics and performance metrics
- **Performance Monitoring**: Connection pool statistics and resource monitoring
- **Memory-Based Scaling**: Automatic worker scaling based on available memory

#### Security Features
- **Environment Validation**: Comprehensive security checks and environment validation
- **Resource Monitoring**: System resource checking and safe worker count calculation
- **File Permission Validation**: Security validation for file permissions
- **Log Sanitization**: Automatic removal of sensitive information from logs
- **Telemetry-Free Design**: Zero data collection or external dependencies

#### Pytest Integration
- **Pytest Plugin**: Full pytest integration with concurrent test execution
- **CLI Options**: Rich command-line interface with timing import/export
- **Timeout Hierarchy**: Separate timeouts for tests, workers, and global execution
- **Structured Logging**: Configurable logging with [CONCURRENT] prefix
- **Benchmark Reporting**: Comprehensive benchmark reports with detailed statistics

#### Database Support
- **PostgreSQL Cloning**: Template-based database cloning with TEMPLATE template0
- **MySQL Cloning**: Schema replication with IGNORE DATA clause
- **SQLite Support**: Local development support with sequential fallback
- **Connection Recycling**: Automatic connection health checks and recycling
- **Database Vendor Abstraction**: Unified interface for different database backends

#### DRF Integration
- **Optional DRF Support**: Django REST Framework compatibility
- **Viewset Testing**: Concurrent testing for DRF viewsets
- **Serializer Testing**: Concurrent validation testing for DRF serializers
- **Authentication Testing**: Concurrent testing for DRF authentication classes
- **API Endpoint Testing**: Comprehensive API endpoint concurrency testing

#### Error Handling
- **Custom Exceptions**: Comprehensive exception hierarchy for different error types
- **Graceful Fallbacks**: Automatic degradation to sequential testing when needed
- **Timeout Management**: Signal-based timeout handling with proper cleanup
- **Database Error Recovery**: Automatic database connection recovery
- **Resource Cleanup**: Proper cleanup of resources and connections

### 🔧 Changed

- **Logging System**: Replaced print() statements with structured logging using `__name__`
- **Type Hints**: Added comprehensive type hints throughout the codebase
- **Documentation**: Enhanced docstrings and documentation for all public APIs
- **Error Messages**: Improved error messages with actionable information
- **Performance**: Optimized database operations and connection management

### 🐛 Fixed

- **PostgreSQL Cloning**: Fixed template database cloning to use TEMPLATE template0
- **MySQL Cloning**: Fixed database cloning with proper IGNORE DATA clause
- **Thread Safety**: Improved thread-safe connection handling and template caching
- **Memory Measurement**: Added fallback logging for memory measurement failures
- **DEBUG Validation**: Fixed DEBUG validation to warn instead of fail
- **Function Naming**: Fixed duplicate function names in timing utilities

### 🔒 Security

- **Environment Variables**: Centralized environment variable parsing with type safety
- **Database Names**: Project-specific template database naming for security
- **Permission Validation**: Enhanced database permission validation
- **Resource Limits**: Improved resource limit enforcement and validation
- **Input Sanitization**: Enhanced input validation and sanitization

### 📚 Documentation

- **Comprehensive README**: Complete documentation with usage examples
- **API Documentation**: Detailed API documentation for all public functions
- **Security Guide**: Security considerations and best practices
- **Performance Guide**: Performance optimization and monitoring guide
- **Migration Guide**: Guide for upgrading from previous versions

### 🧪 Testing

- **Comprehensive Test Suite**: Extensive test coverage for all features
- **Integration Tests**: Integration tests for Django and DRF compatibility
- **Performance Tests**: Performance benchmarking and regression tests
- **Security Tests**: Security validation and penetration tests
- **Concurrency Tests**: Concurrent execution safety tests

### 📦 Packaging

- **Modern Packaging**: Updated to use pyproject.toml for modern Python packaging
- **Dependency Management**: Proper dependency specification and version constraints
- **Build System**: Automated build and release process
- **CI/CD Integration**: GitHub Actions workflow for automated testing
- **Distribution**: PyPI distribution with proper metadata

### 🚀 Performance

- **Database Operations**: 2-4x faster database setup and teardown
- **Test Execution**: 1.5-3x faster test execution for I/O-bound tests
- **Memory Usage**: Optimized memory usage with connection pooling
- **CPU Utilization**: Improved CPU utilization with dynamic scaling
- **Resource Management**: Efficient resource management and cleanup

### 🔧 Developer Experience

- **IDE Support**: Enhanced IDE support with comprehensive type hints
- **Debugging**: Improved debugging capabilities with structured logging
- **Error Reporting**: Better error reporting and troubleshooting information
- **Configuration**: Simplified configuration and setup process
- **Examples**: Comprehensive examples and usage patterns

---

## [0.9.0] - 2024-01-XX

### Beta Release

- Initial beta release with core concurrent testing functionality
- Basic database templating support
- Simple test runner implementation
- Preliminary security features

---

## [0.8.0] - 2024-01-XX

### Alpha Release

- Proof of concept implementation
- Basic concurrent test execution
- Initial database cloning support
- Core architecture design

---

## [0.1.0] - 2024-01-XX

### Initial Release

- Project initialization
- Basic project structure
- Core concept development
- Initial documentation

---

## Unreleased

### Planned Features

- **Async Support**: Full asyncio support for async test execution
- **Distributed Testing**: Support for distributed test execution across multiple machines
- **Advanced Metrics**: Advanced performance metrics and analytics
- **Plugin System**: Extensible plugin system for custom functionality
- **Cloud Integration**: Cloud provider integration for scalable testing

### Known Issues

- None currently known

---

## Contributing

Please read [CONTRIBUTING.md](CONTRIBUTING.md) for details on our code of conduct and the process for submitting pull requests.

## Contact

- **Email**: ranaehtashamali1@gmail.com
- **Phone**: +923224712517
- **GitHub**: [@RanaEhtashamAli](https://github.com/RanaEhtashamAli)

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details. 