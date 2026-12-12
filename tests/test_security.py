"""
Security tests for django-concurrent-test package.
"""

import os
import unittest
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from django_concurrent_test.exceptions import (
    PermissionException,
    SecurityException,
)
from django_concurrent_test.security import (
    MAX_IDENTIFIER_LENGTH,
    assert_safe_identifier,
    check_telemetry_disabled,
    get_safe_worker_count,
    get_safe_worker_database_name,
    is_production_database,
    sanitize_database_name,
    sanitize_log_output,
    usable_cpu_count,
    validate_database_configuration,
    validate_database_permissions,
    validate_environment,
)


class SecurityValidationTests(TestCase):
    """Test security validation functions."""

    def setUp(self):
        """Set up test environment."""
        # Clear environment variables
        for key in ["DJANGO_ENABLE_CONCURRENT", "NO_TELEMETRY"]:
            if key in os.environ:
                del os.environ[key]

    def test_validate_environment_accepts_sane_settings(self):
        """A worker count and timeout inside the limits pass validation.

        get_safe_worker_count is patched for the same reason its sibling
        below patches it: the real one reads the host's CPUs and memory, so
        leaving it unpatched made the assertion "2 workers is sane" a claim
        about whatever machine ran the suite. It failed on every 2-vCPU CI
        runner while passing on a developer laptop.
        """
        with patch(
            "django_concurrent_test.security.get_safe_worker_count", return_value=4
        ):
            with patch.dict(
                os.environ, {"DJANGO_TEST_WORKERS": "2", "DJANGO_TEST_TIMEOUT": "300"}
            ):
                # Should not raise any exception
                validate_environment()

    def test_validate_environment_rejects_excessive_workers(self):
        """A worker count above the machine's safe ceiling is refused."""
        with patch(
            "django_concurrent_test.security.get_safe_worker_count", return_value=4
        ):
            with patch.dict(os.environ, {"DJANGO_TEST_WORKERS": "64"}):
                with self.assertRaises(SecurityException) as cm:
                    validate_environment()

        self.assertIn("exceeds maximum safe limit", str(cm.exception))

    def test_validate_environment_rejects_out_of_range_timeout(self):
        """A timeout outside 1-3600 seconds is refused."""
        for bad_timeout in ("0", "7200"):
            with self.subTest(timeout=bad_timeout):
                with patch.dict(os.environ, {"DJANGO_TEST_TIMEOUT": bad_timeout}):
                    with self.assertRaises(SecurityException) as cm:
                        validate_environment()

                self.assertIn("Invalid timeout value", str(cm.exception))

    # validate_environment no longer owns the enable / DEBUG / telemetry
    # checks those earlier tests asserted on.  Enablement is decided by
    # ConcurrentTestRunner._is_concurrent_enabled and telemetry by
    # check_telemetry_disabled, each covered by its own tests.


# DatabaseNameValidationTests was removed: it tested is_production_database()
# and is_supported_database(), neither of which has ever existed in this
# package.  Supported-backend detection lives in db.get_database_cloner and
# is covered by tests/test_database.py.


class LogSanitizationTests(TestCase):
    """Secrets must be stripped from log output without raising."""

    def test_redacts_sensitive_values(self):
        self.assertEqual(sanitize_log_output("password=hunter2"), "password=***")
        self.assertEqual(sanitize_log_output("secret: abc123"), "secret=***")
        self.assertEqual(sanitize_log_output("token=xyz"), "token=***")

    def test_is_case_insensitive(self):
        self.assertEqual(sanitize_log_output("PASSWORD=hunter2"), "PASSWORD=***")

    def test_leaves_ordinary_text_alone(self):
        self.assertEqual(
            sanitize_log_output("connecting to test_main"),
            "connecting to test_main",
        )

    def test_redacts_within_a_longer_line(self):
        self.assertEqual(
            sanitize_log_output("db url: postgres://u password=hunter2 end"),
            "db url: postgres://u password=*** end",
        )


class ProductionDatabaseDetectionTests(TestCase):
    """Test production database name detection."""

    def test_prod_prefix(self):
        self.assertTrue(is_production_database("prod_main"))
        self.assertTrue(is_production_database("prod_myapp"))

    def test_production_name(self):
        self.assertTrue(is_production_database("production"))
        self.assertTrue(is_production_database("production_db"))

    def test_live_name(self):
        self.assertTrue(is_production_database("live_main"))
        self.assertTrue(is_production_database("myapp_live"))

    def test_staging_name(self):
        self.assertTrue(is_production_database("staging_main"))
        self.assertTrue(is_production_database("myapp_staging"))

    def test_case_insensitive(self):
        self.assertTrue(is_production_database("PROD_MAIN"))
        self.assertTrue(is_production_database("Production"))

    def test_test_names_are_exempt(self):
        self.assertFalse(is_production_database("test_main"))
        self.assertFalse(is_production_database("dev_test"))
        self.assertFalse(is_production_database("ci_test"))
        self.assertFalse(is_production_database("myapp_test"))
        self.assertFalse(is_production_database("myapp_testing"))

    def test_test_exemption_wins_over_production_pattern(self):
        # Predictability: the exemption is checked first, so a name carrying
        # both signals is treated as a test database.
        self.assertFalse(is_production_database("prod_test"))
        self.assertFalse(is_production_database("test_production"))

    def test_empty_and_none(self):
        self.assertFalse(is_production_database(""))
        self.assertFalse(is_production_database(None))

    def test_ordinary_names(self):
        self.assertFalse(is_production_database("myapp"))
        self.assertFalse(is_production_database("scratch_db"))

    def test_production_suffix_and_infix(self):
        # The suffix convention is at least as common as the prefix one.
        self.assertTrue(is_production_database("myapp_prod"))
        self.assertTrue(is_production_database("billing_prod_db"))

    def test_sqlite_paths(self):
        # For SQLite, NAME is a filesystem path, so the signal can sit in any
        # path component.
        self.assertTrue(is_production_database("/var/lib/myapp/prod_main.sqlite3"))
        self.assertTrue(is_production_database("/srv/prod_billing/app.db"))
        self.assertFalse(is_production_database("/home/dev/myapp/test_db.sqlite3"))

    def test_words_merely_containing_test_are_not_exempt(self):
        # 'latest' and 'contest' contain "test" but say nothing about testing.
        self.assertTrue(is_production_database("latest_live"))
        self.assertTrue(is_production_database("contest_live"))
        self.assertTrue(is_production_database("attestation_prod"))

    def test_words_merely_containing_production_patterns_are_safe(self):
        # A guard that refuses 'delivery_dev' teaches users to disable it.
        self.assertFalse(is_production_database("delivery"))
        self.assertFalse(is_production_database("delivery_dev"))
        self.assertFalse(is_production_database("olive_oil"))
        self.assertFalse(is_production_database("product_catalog"))
        self.assertFalse(is_production_database("/home/dev/livestream/db.sqlite3"))


class ProductionDatabaseGuardTests(TestCase):
    """Test the production database guard over settings.DATABASES."""

    def test_test_database_passes(self):
        with override_settings(DATABASES={"default": {"NAME": "test_main"}}):
            validate_database_configuration()

    def test_missing_test_dict_does_not_raise(self):
        # The common case: no TEST key at all.
        with override_settings(DATABASES={"default": {"NAME": "myapp_test"}}):
            validate_database_configuration()

    def test_production_name_refused(self):
        with override_settings(DATABASES={"default": {"NAME": "prod_main"}}):
            with self.assertRaises(SecurityException) as cm:
                validate_database_configuration()
        self.assertIn("Production-like database name", str(cm.exception))

    def test_production_test_name_refused(self):
        # TEST['NAME'] is the database Django actually creates and destroys.
        with override_settings(
            DATABASES={
                "default": {"NAME": "test_main", "TEST": {"NAME": "production_db"}}
            }
        ):
            with self.assertRaises(SecurityException) as cm:
                validate_database_configuration()
        self.assertIn("Production-like database name", str(cm.exception))
        self.assertIn("production_db", str(cm.exception))

    def test_mirror_alias_is_ignored(self):
        with override_settings(
            DATABASES={
                "default": {"NAME": "test_main"},
                "replica": {"NAME": "prod_replica", "TEST": {"MIRROR": "default"}},
            }
        ):
            validate_database_configuration()

    def test_offending_alias_is_named(self):
        with override_settings(
            DATABASES={
                "default": {"NAME": "test_main"},
                "analytics": {"NAME": "live_warehouse"},
            }
        ):
            with self.assertRaises(SecurityException) as cm:
                validate_database_configuration()
        self.assertIn("analytics", str(cm.exception))

    def test_override_allows_production(self):
        with override_settings(DATABASES={"default": {"NAME": "prod_main"}}):
            with patch.dict(os.environ, {"DJANGO_TEST_ALLOW_PRODUCTION_DB": "True"}):
                with patch("django_concurrent_test.security.logger") as mock_logger:
                    validate_database_configuration()
        mock_logger.warning.assert_called()


class DatabasePermissionTests(TestCase):
    """Test database permission validation."""

    @patch("django_concurrent_test.security.connection")
    def test_validate_database_permissions_success(self, mock_connection):
        """A user holding CREATE DATABASE passes validation."""
        mock_connection.vendor = "postgresql"
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = [True]
        mock_connection.cursor.return_value.__enter__.return_value = mock_cursor

        # Should not raise any exception
        validate_database_permissions()

    @patch("django_concurrent_test.security.connection")
    def test_validate_database_permissions_denied(self, mock_connection):
        """A user without CREATE DATABASE is rejected."""
        mock_connection.vendor = "postgresql"
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = [False]
        mock_connection.cursor.return_value.__enter__.return_value = mock_cursor

        with self.assertRaises(PermissionException) as cm:
            validate_database_permissions()

        self.assertIn("lacks CREATE DATABASE privilege", str(cm.exception))

    @patch("django_concurrent_test.security.connection")
    def test_validate_database_permissions_uncheckable(self, mock_connection):
        """If the privilege cannot be checked, validation warns and continues."""
        mock_connection.vendor = "postgresql"
        mock_connection.cursor.side_effect = Exception("connection lost")

        # Being unable to run the check must not block the test run.
        validate_database_permissions()


class DatabaseNameSanitizationTests(TestCase):
    """Test database name sanitization."""

    def test_sanitize_database_name_valid(self):
        """Test sanitization of valid database names."""
        self.assertEqual(sanitize_database_name("test_main"), "test_main")
        self.assertEqual(sanitize_database_name("test123"), "test123")
        self.assertEqual(sanitize_database_name("test_main_db"), "test_main_db")

    def test_sanitize_database_name_empty(self):
        """An empty name sanitizes to an empty string rather than raising."""
        self.assertEqual(sanitize_database_name(""), "")

    def test_sanitize_database_name_dangerous_chars(self):
        """Unsafe characters are replaced, which is what blocks injection."""
        self.assertEqual(sanitize_database_name("test-main"), "test_main")
        self.assertEqual(
            sanitize_database_name('test"; DROP DATABASE x; --'),
            "test___DROP_DATABASE_x____",
        )

    def test_sanitize_database_name_leading_digit(self):
        """A leading digit is prefixed so the result is a valid identifier."""
        self.assertEqual(sanitize_database_name("1test"), "_1test")

    def test_sanitize_database_name_length_limit(self):
        """Names are truncated to PostgreSQL's 63 character identifier limit."""
        self.assertEqual(len(sanitize_database_name("t" * 100)), 63)

    def test_get_safe_worker_database_name_valid(self):
        """Test generation of safe worker database name."""
        result = get_safe_worker_database_name("test_main", 1)
        self.assertEqual(result, "test_main_worker_1")

    def test_get_safe_worker_database_name_sanitizes_base(self):
        """The base name is sanitized before the worker suffix is appended."""
        self.assertEqual(get_safe_worker_database_name("my-db", 1), "my_db_worker_1")


class TelemetryTests(TestCase):
    """Test telemetry validation."""

    def test_check_telemetry_disabled_enabled(self):
        """Opting telemetry on is refused: this package collects nothing."""
        with patch.dict(os.environ, {"DJANGO_TEST_TELEMETRY": "True"}):
            with self.assertRaises(SecurityException) as cm:
                check_telemetry_disabled()

        self.assertIn("does not collect telemetry", str(cm.exception))

    def test_check_telemetry_disabled_disabled(self):
        """Test telemetry check when telemetry is disabled."""
        os.environ["NO_TELEMETRY"] = "1"

        # Should not raise any exception
        check_telemetry_disabled()


class WorkerCountTests(TestCase):
    """Test worker count validation and generation."""

    # get_safe_worker_count combines two limits: the CPUs available to this
    # process (usable_cpu_count) and available memory at 0.5 GB per worker.
    # It does not read DJANGO_TEST_WORKERS -- the runner applies that
    # override itself.

    @patch("django_concurrent_test.security.usable_cpu_count", return_value=8)
    @patch("django_concurrent_test.security.psutil")
    def test_get_safe_worker_count_uses_cpu_and_memory(self, mock_psutil, _cpus):
        """The count is the lower of the CPU- and memory-derived limits."""
        mock_psutil.virtual_memory.return_value = MagicMock(available=16 * (1024**3))

        # CPU gives int(8 * 0.75) = 6; memory gives 16 / 0.5 = 32.
        self.assertEqual(get_safe_worker_count(), 6)

    @patch("django_concurrent_test.security.usable_cpu_count", return_value=16)
    @patch("django_concurrent_test.security.psutil")
    def test_get_safe_worker_count_memory_bound(self, mock_psutil, _cpus):
        """Low memory caps the count below what the CPUs would allow."""
        mock_psutil.virtual_memory.return_value = MagicMock(available=1 * (1024**3))

        # Memory gives int(1 / 0.5) = 2, below the CPU-derived 12.
        self.assertEqual(get_safe_worker_count(), 2)

    @patch("django_concurrent_test.security.usable_cpu_count", return_value=128)
    @patch("django_concurrent_test.security.psutil")
    def test_get_safe_worker_count_hard_ceiling(self, mock_psutil, _cpus):
        """However large the machine, the count is capped at 16."""
        mock_psutil.virtual_memory.return_value = MagicMock(available=512 * (1024**3))

        self.assertEqual(get_safe_worker_count(), 16)

    @patch("django_concurrent_test.security.usable_cpu_count", return_value=2)
    @patch("django_concurrent_test.security.psutil")
    def test_two_cpus_still_get_two_workers(self, mock_psutil, _cpus):
        """A two-CPU machine must not be told to run a single worker.

        int(2 * 0.75) is 1, so the plain 75% rule reduced the most common CI
        runner size to one worker -- at which point the runner takes its
        sequential fallback and this package does nothing. Three tests in
        this suite failed on CI for that reason and passed locally.
        """
        mock_psutil.virtual_memory.return_value = MagicMock(available=8 * (1024**3))

        self.assertEqual(get_safe_worker_count(), 2)

    @patch("django_concurrent_test.security.usable_cpu_count", return_value=1)
    @patch("django_concurrent_test.security.psutil")
    def test_single_cpu_gets_one_worker(self, mock_psutil, _cpus):
        """A genuinely single-CPU machine is still allowed exactly one."""
        mock_psutil.virtual_memory.return_value = MagicMock(available=8 * (1024**3))

        self.assertEqual(get_safe_worker_count(), 1)

    @patch(
        "django_concurrent_test.security.usable_cpu_count",
        side_effect=Exception("no /proc"),
    )
    def test_get_safe_worker_count_falls_back_on_error(self, _cpus):
        """If the machine cannot be inspected, a conservative default is used."""
        self.assertEqual(get_safe_worker_count(), 4)


class UsableCpuCountTests(TestCase):
    """Test the CPU-count source behind get_safe_worker_count."""

    def test_prefers_scheduler_affinity(self):
        """A cgroup or taskset limit is the only honest answer in a container.

        psutil reports the host's CPUs even when the process is pinned to a
        subset, so a container limited to 2 CPUs on a 64-core host would be
        handed 48 workers.
        """
        with patch(
            "django_concurrent_test.security.os.sched_getaffinity",
            return_value={0, 1, 2},
        ) as mock_affinity:
            self.assertEqual(usable_cpu_count(), 3)
        mock_affinity.assert_called_once_with(0)

    def test_counts_logical_cpus_not_physical_cores(self):
        """Falls back to logical CPUs where sched_getaffinity is absent.

        The previous implementation asked psutil for *physical* cores. In a
        VM that returns 1 whatever was allocated, which is what made every
        2-vCPU runner look single-core.
        """
        with (
            patch(
                "django_concurrent_test.security.os.sched_getaffinity",
                side_effect=AttributeError,
            ),
            patch("django_concurrent_test.security.psutil") as mock_psutil,
        ):
            mock_psutil.cpu_count.return_value = 4
            self.assertEqual(usable_cpu_count(), 4)
        mock_psutil.cpu_count.assert_called_once_with(logical=True)

    def test_never_returns_zero(self):
        """Every path is clamped to at least one."""
        with (
            patch(
                "django_concurrent_test.security.os.sched_getaffinity",
                side_effect=AttributeError,
            ),
            patch("django_concurrent_test.security.psutil") as mock_psutil,
            patch("django_concurrent_test.security.os.cpu_count", return_value=None),
        ):
            mock_psutil.cpu_count.return_value = 0
            self.assertEqual(usable_cpu_count(), 1)


if __name__ == "__main__":
    unittest.main()


class PackageMetadataTests(TestCase):
    """Keep the declared version in one place."""

    def test_pyproject_reads_the_version_from_the_package(self):
        """pyproject.toml must not spell the version out a second time.

        The two drifted once already: the 1.0.1 release bumped
        pyproject.toml and left __version__ at 1.0.0, so anything reporting
        the installed version was wrong. The fix was to declare the version
        dynamic and have the build read the package attribute, which this
        test pins -- reintroducing a literal `version = "..."` is what the
        drift looked like, so it fails here.
        """
        import re
        from pathlib import Path

        text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()

        self.assertIsNone(
            re.search(r'^version\s*=\s*"[^"]+"', text, re.MULTILINE),
            "pyproject.toml spells the version out; it should be dynamic",
        )
        self.assertIn('dynamic = ["version"]', text)
        self.assertIn('version = {attr = "django_concurrent_test.__version__"}', text)

    def test_dunder_version_matches_the_distribution_metadata(self):
        """__version__ and the installed metadata must agree.

        This is the invariant that actually matters to a caller: a bug
        report or a compatibility check reads one of the two, and they must
        not disagree. Skipped when the package is not installed, since there
        is then no metadata to compare against.
        """
        from importlib.metadata import PackageNotFoundError
        from importlib.metadata import version as dist_version

        import django_concurrent_test

        try:
            installed = dist_version("django-concurrent-test")
        except PackageNotFoundError:  # pragma: no cover - running from a tree
            self.skipTest("django-concurrent-test is not installed")

        self.assertEqual(django_concurrent_test.__version__, installed)

    def test_no_version_strings_are_hardcoded_elsewhere(self):
        """Only __init__ and pyproject may spell the version out.

        A third copy was stamped into exported benchmark JSON and silently
        went stale, reporting 1.0.0 long after the 1.0.1 release.
        """
        import re
        from pathlib import Path

        package = Path(__file__).resolve().parent.parent / "django_concurrent_test"
        offenders = []
        for path in package.glob("*.py"):
            if path.name == "__init__.py":
                continue
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if re.search(r"['\"]\d+\.\d+\.\d+['\"]", line):
                    offenders.append(f"{path.name}:{number}: {line.strip()}")

        self.assertEqual(offenders, [], "hardcoded version strings: " + str(offenders))

    def test_database_drivers_are_not_runtime_dependencies(self):
        """Installing must not require compiling a database driver.

        The package never imports psycopg2 or MySQLdb -- it goes through
        Django's connection abstraction -- and the host project already
        installs whichever driver it uses. Declaring them as runtime
        dependencies made `pip install` fail on any machine without MySQL C
        headers, for every user including SQLite-only ones.
        """
        import re
        from pathlib import Path

        pyproject = (
            Path(__file__).resolve().parent.parent / "pyproject.toml"
        ).read_text()
        runtime = re.search(
            r"^dependencies = \[(.*?)^\]", pyproject, re.MULTILINE | re.DOTALL
        )
        self.assertIsNotNone(runtime, "no runtime dependencies block found")

        declared = runtime.group(1).lower()
        for driver in ("psycopg2", "mysqlclient"):
            self.assertNotIn(
                driver,
                declared,
                f"{driver} must be an optional extra, not a runtime dependency",
            )


class SafeIdentifierTests(TestCase):
    """assert_safe_identifier guards the names that reach SQL directly."""

    def test_accepts_a_plain_identifier(self):
        self.assertEqual(assert_safe_identifier("test_db_worker_1"), "test_db_worker_1")

    def test_refuses_a_name_carrying_a_statement(self):
        with self.assertRaises(SecurityException):
            assert_safe_identifier("test_db; DROP DATABASE prod")

    def test_refuses_punctuation_and_leading_digits(self):
        for bad in ("test-db", "test db", '"test_db"', "1db"):
            with self.subTest(name=bad):
                with self.assertRaises(SecurityException):
                    assert_safe_identifier(bad)

    def test_refuses_a_name_over_the_identifier_limit(self):
        with self.assertRaises(SecurityException):
            assert_safe_identifier("d" * (MAX_IDENTIFIER_LENGTH + 1))

    def test_refuses_a_non_string(self):
        with self.assertRaises(SecurityException):
            assert_safe_identifier(None)

    def test_the_message_says_what_the_name_was_for(self):
        with self.assertRaises(SecurityException) as caught:
            assert_safe_identifier("bad-name", "template database name")
        self.assertIn("template database name", str(caught.exception))
