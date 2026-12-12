"""
Tests for the ConcurrentTestRunner class.
"""

import os
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings
from django.test.runner import DiscoverRunner

from django_concurrent_test.exceptions import (
    DatabaseTemplateException,
    SecurityException,
    UnsupportedDatabase,
)
from django_concurrent_test.runner import ConcurrentTestRunner


class _SampleTestsA(unittest.TestCase):
    def test_one(self):
        pass

    def test_two(self):
        pass


class _SampleTestsB(unittest.TestCase):
    def test_one(self):
        pass

    def test_two(self):
        pass


def make_tests_from_two_classes():
    """Return real test instances drawn from two distinct TestCase classes.

    The chunker keeps every test of a class on one worker, so test doubles that
    share a class (such as MagicMock) can never be split across workers.
    """
    loader = unittest.TestLoader()
    return list(loader.loadTestsFromTestCase(_SampleTestsA)) + list(
        loader.loadTestsFromTestCase(_SampleTestsB)
    )


class ConcurrentTestRunnerTests(TestCase):
    """Test ConcurrentTestRunner class."""

    def setUp(self):
        """Set up test environment."""
        # Clear environment variables
        for key in [
            "DJANGO_ENABLE_CONCURRENT",
            "DJANGO_TEST_WORKERS",
            "DJANGO_TEST_TIMEOUT",
            "DJANGO_TEST_BENCHMARK",
        ]:
            if key in os.environ:
                del os.environ[key]

    def test_init_default_values(self):
        """Test ConcurrentTestRunner initialization with default values."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 4

            runner = ConcurrentTestRunner()

            self.assertEqual(runner.worker_count, 4)
            self.assertEqual(runner.timeout, 300)
            self.assertFalse(runner.benchmark)
            self.assertIsNone(runner.junit_xml)

    def test_init_custom_values(self):
        """Test ConcurrentTestRunner initialization with custom values."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 4

            runner = ConcurrentTestRunner(benchmark=True, junitxml="results.xml")

            self.assertEqual(runner.worker_count, 4)
            self.assertEqual(runner.timeout, 300)
            self.assertTrue(runner.benchmark)
            self.assertEqual(runner.junit_xml, "results.xml")

    def test_init_environment_override(self):
        """Test ConcurrentTestRunner initialization with environment override."""
        os.environ["DJANGO_TEST_WORKERS"] = "6"
        os.environ["DJANGO_TEST_TIMEOUT"] = "600"
        os.environ["DJANGO_TEST_BENCHMARK"] = "True"

        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 6

            runner = ConcurrentTestRunner()

            self.assertEqual(runner.worker_count, 6)
            self.assertEqual(runner.timeout, 600)
            self.assertTrue(runner.benchmark)

    def test_split_suites_no_labels(self):
        """split_suites discovers every test when given no labels.

        Splitting tests across workers is AdaptiveChunker.chunk_tests' job
        (it keeps each TestCase class on one worker); split_suites only
        flattens discovery into individual tests.
        """
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            mock_suite = [MagicMock() for _ in range(10)]
            runner.build_suite = MagicMock(return_value=mock_suite)

            tests = runner.split_suites([])

            self.assertEqual(len(tests), 10)
            runner.build_suite.assert_called_once_with()

    def test_split_suites_with_labels(self):
        """split_suites passes the given labels through to build_suite."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            mock_suite = [MagicMock() for _ in range(6)]
            runner.build_suite = MagicMock(return_value=mock_suite)

            tests = runner.split_suites(["app1", "app2"])

            self.assertEqual(len(tests), 6)
            runner.build_suite.assert_called_with(["app1", "app2"])

    def test_split_suites_empty_suite(self):
        """split_suites returns nothing when discovery finds nothing."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()
            runner.build_suite = MagicMock(return_value=[])

            tests = runner.split_suites([])

            self.assertEqual(tests, [])

    @patch("django_concurrent_test.runner.setup_test_databases_with_connections")
    def test_clone_databases_for_workers_success(self, mock_setup):
        """Worker databases are cloned once the test database exists."""
        expected = {
            0: ("test_worker_0", MagicMock()),
            1: ("test_worker_1", MagicMock()),
        }
        mock_setup.return_value = expected

        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            result = runner._clone_databases_for_workers(2)

            self.assertEqual(result, expected)
            mock_setup.assert_called_with(2)

    @patch("django_concurrent_test.runner.setup_test_databases_with_connections")
    def test_clone_databases_for_workers_failure(self, mock_setup):
        """A cloning failure is surfaced as DatabaseTemplateException."""
        mock_setup.side_effect = Exception("Setup failed")

        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            with self.assertRaises(DatabaseTemplateException) as cm:
                runner._clone_databases_for_workers(2)

            self.assertIn("Failed to clone test databases", str(cm.exception))

    @patch("django_concurrent_test.runner.clear_connection_pool")
    @patch("django_concurrent_test.runner.teardown_test_databases_with_connections")
    def test_teardown_databases_success(self, mock_teardown, mock_clear_pool):
        """Teardown drops the worker databases and clears the pool."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            worker_connections = {0: ("test_worker_0", MagicMock())}
            runner._teardown_databases(worker_connections)

            mock_teardown.assert_called_with(worker_connections)
            mock_clear_pool.assert_called_once()

    @patch("django_concurrent_test.runner.clear_connection_pool")
    @patch("django_concurrent_test.runner.teardown_test_databases_with_connections")
    def test_teardown_databases_failure(self, mock_teardown, mock_clear_pool):
        """A teardown failure is logged, never raised."""
        mock_teardown.side_effect = Exception("Teardown failed")

        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            # Should not raise exception, just log warning
            runner._teardown_databases({0: ("test_worker_0", MagicMock())})

    def test_run_concurrent_tests_success(self):
        """Failures reported by each worker are summed."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()
            runner._run_worker_tests_with_retry = MagicMock(
                side_effect=[
                    {"failures": 0, "test_metrics": []},
                    {"failures": 1, "test_metrics": []},
                ]
            )

            chunks = [[MagicMock()], [MagicMock()]]
            worker_connections = {
                0: ("test_worker_0", MagicMock()),
                1: ("test_worker_1", MagicMock()),
            }

            result = runner._run_concurrent_tests(chunks, worker_connections)

            self.assertEqual(result, 1)  # Total failures
            self.assertEqual(len(runner.worker_results), 2)

    def test_run_concurrent_tests_timeout(self):
        """A worker still running at the global timeout counts as a failure."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()
            runner.global_timeout = 1

            started = threading.Event()

            def never_finishes(*args, **kwargs):
                started.set()
                time.sleep(30)
                return {"failures": 0, "test_metrics": []}

            runner._run_worker_tests_with_retry = MagicMock(side_effect=never_finishes)

            result = runner._run_concurrent_tests(
                [[MagicMock()]], {0: ("test_worker_0", MagicMock())}
            )

            self.assertTrue(started.is_set())
            self.assertEqual(result, 1)  # Timeout counts as failure

    def test_run_concurrent_tests_exception(self):
        """An exception escaping a worker counts as a failure."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()
            runner._run_worker_tests_with_retry = MagicMock(
                side_effect=Exception("Worker error")
            )

            result = runner._run_concurrent_tests(
                [[MagicMock()]], {0: ("test_worker_0", MagicMock())}
            )

            self.assertEqual(result, 1)  # Exception counts as failure
            self.assertEqual(runner.worker_results[0]["error"], "Worker error")

    def test_generate_benchmark_report(self):
        """Benchmark output goes to the logger, not print."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner(benchmark=True)
            runner.start_time = 100.0
            runner.end_time = 110.0
            runner._total_test_count = 2
            runner.worker_results = {
                0: {"duration": 5.0, "failures": 0, "db_operations": 2, "db_errors": 0},
                1: {"duration": 6.0, "failures": 1, "db_operations": 2, "db_errors": 0},
            }

            with patch("django_concurrent_test.runner.logger") as mock_logger:
                runner._generate_benchmark_report()

                mock_logger.info.assert_called()
                logged = [c[0][0] for c in mock_logger.info.call_args_list]
                self.assertTrue(
                    any("Benchmark Report" in message for message in logged), logged
                )

    def test_fallback_to_sequential(self):
        """Test fallback to sequential testing."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            # Mock parent run_tests method
            with patch.object(DiscoverRunner, "run_tests") as mock_parent_run:
                mock_parent_run.return_value = 0

                result = runner._fallback_to_sequential(["app1"], verbosity=2)

                self.assertEqual(result, 0)
                mock_parent_run.assert_called_with(["app1"], verbosity=2)

    def test_run_suite(self):
        """Test running a single test suite."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            # run_suite delegates through super(), so the parent method is
            # what has to be patched — rebinding the DiscoverRunner name in
            # the runner module would leave super() untouched.
            with patch.object(DiscoverRunner, "run_suite") as mock_parent_run_suite:
                mock_parent_run_suite.return_value = 1

                suite = [MagicMock()]
                result = runner.run_suite(suite)

                self.assertEqual(result, 1)
                mock_parent_run_suite.assert_called_with(suite)


# Concurrency is opt-in; without this the runner short-circuits to the
# sequential path and none of the orchestration below is exercised.
@override_settings(CONCURRENT_TEST={"ENABLED": True})
class ConcurrentTestRunnerIntegrationTests(TestCase):
    """Integration tests for ConcurrentTestRunner."""

    def setUp(self):
        """Set up test environment."""
        # Clear environment variables
        for key in [
            "DJANGO_ENABLE_CONCURRENT",
            "DJANGO_TEST_WORKERS",
            "DJANGO_TEST_TIMEOUT",
            "DJANGO_TEST_BENCHMARK",
        ]:
            if key in os.environ:
                del os.environ[key]

    @patch("django_concurrent_test.runner.validate_environment")
    @patch("django_concurrent_test.runner.check_telemetry_disabled")
    def test_run_tests_success(self, mock_check_telemetry, mock_validate):
        """Test successful test run."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            # Two distinct classes, so chunking can fill two workers: tests of
            # one class always land together, so MagicMocks (which all share a
            # class) would collapse into a single chunk.
            runner.split_suites = MagicMock(return_value=make_tests_from_two_classes())

            # Stub the database lifecycle; this asserts on orchestration, not
            # on real cloning.
            runner.setup_databases = MagicMock(return_value=[])
            runner.teardown_databases = MagicMock()
            runner._clone_databases_for_workers = MagicMock(
                return_value={
                    0: ("test_worker_0", MagicMock()),
                    1: ("test_worker_1", MagicMock()),
                }
            )
            runner._teardown_databases = MagicMock()
            runner._run_concurrent_tests = MagicMock(return_value=0)

            result = runner.run_tests(["app1"])

            self.assertEqual(result, 0)
            mock_validate.assert_called_once()
            mock_check_telemetry.assert_called_once()
            runner.setup_databases.assert_called_once()
            runner._clone_databases_for_workers.assert_called_once_with(2)
            runner._run_concurrent_tests.assert_called_once()
            runner._teardown_databases.assert_called_once()
            runner.teardown_databases.assert_called_once()

    @patch("django_concurrent_test.runner.validate_environment")
    def test_run_tests_security_exception(self, mock_validate):
        """Test test run with security exception."""
        mock_validate.side_effect = SecurityException("Security check failed")

        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            # Mock fallback method
            with patch.object(runner, "_fallback_to_sequential") as mock_fallback:
                mock_fallback.return_value = 0

                result = runner.run_tests(["app1"])

                self.assertEqual(result, 0)
                mock_fallback.assert_called_with(["app1"])

    @patch("django_concurrent_test.runner.validate_environment")
    def test_run_tests_unsupported_database(self, mock_validate):
        """Test test run with unsupported database."""
        mock_validate.side_effect = UnsupportedDatabase("Database not supported")

        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            # Mock fallback method
            with patch.object(runner, "_fallback_to_sequential") as mock_fallback:
                mock_fallback.return_value = 0

                result = runner.run_tests(["app1"])

                self.assertEqual(result, 0)
                mock_fallback.assert_called_with(["app1"])

    @patch("django_concurrent_test.runner.validate_database_configuration")
    def test_guard_runs_even_when_concurrency_disabled(self, mock_guard):
        """The guard must not depend on concurrency being enabled.

        A sequential run through this runner still has Django create and drop
        the configured test database, so the check has to happen either way.
        """
        with override_settings(CONCURRENT_TEST={"ENABLED": False}):
            runner = ConcurrentTestRunner()
            with patch.object(runner, "_fallback_to_sequential", return_value=0):
                runner.run_tests(["app1"])

        mock_guard.assert_called_once()

    def test_guard_refuses_real_production_settings_end_to_end(self):
        """Drive the real guard, not a stand-in, and prove nothing is created."""
        runner = ConcurrentTestRunner()

        with override_settings(
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": "test_main",
                    "TEST": {"NAME": "prod_main"},
                }
            }
        ):
            with patch.object(runner, "setup_databases") as mock_setup:
                with patch.object(runner, "_fallback_to_sequential") as mock_fallback:
                    with self.assertRaises(SecurityException) as cm:
                        runner.run_tests(["app1"])

                    mock_setup.assert_not_called()
                    mock_fallback.assert_not_called()

        self.assertIn("Production-like database name", str(cm.exception))

    @patch("django_concurrent_test.runner.validate_database_configuration")
    def test_run_tests_checks_database_configuration(self, mock_guard):
        """The guard runs before any database is created."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count", return_value=2
        ):
            runner = ConcurrentTestRunner()
            runner.split_suites = MagicMock(return_value=make_tests_from_two_classes())
            runner.setup_databases = MagicMock(return_value=[])
            runner.teardown_databases = MagicMock()
            runner._clone_databases_for_workers = MagicMock(
                return_value={
                    0: ("test_worker_0", MagicMock()),
                    1: ("test_worker_1", MagicMock()),
                }
            )
            runner._teardown_databases = MagicMock()
            runner._run_concurrent_tests = MagicMock(return_value=0)

            runner.run_tests(["app1"])

        mock_guard.assert_called_once()

    @patch("django_concurrent_test.runner.validate_database_configuration")
    def test_run_tests_production_database_aborts(self, mock_guard):
        """A production-like database aborts rather than running sequentially.

        Falling back would still let Django create and destroy that database,
        so the refusal must propagate out of run_tests.
        """
        mock_guard.side_effect = SecurityException(
            "Production-like database name 'prod_main'"
        )

        with patch(
            "django_concurrent_test.runner.get_safe_worker_count", return_value=2
        ):
            runner = ConcurrentTestRunner()
            runner.split_suites = MagicMock(return_value=make_tests_from_two_classes())

            with patch.object(runner, "_fallback_to_sequential") as mock_fallback:
                with self.assertRaises(SecurityException):
                    runner.run_tests(["app1"])

                mock_fallback.assert_not_called()

    @patch("django_concurrent_test.runner.validate_environment")
    def test_run_tests_single_suite(self, mock_validate):
        """Test test run with single test suite."""
        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            # Mock split_suites to return single suite
            runner.split_suites = MagicMock(return_value=[MagicMock()])

            # Too few tests to parallelise, so the runner must hand the whole
            # suite to the sequential path instead of spinning up workers.
            with patch.object(runner, "_fallback_to_sequential") as mock_fallback:
                mock_fallback.return_value = 0

                result = runner.run_tests(["app1"])

                self.assertEqual(result, 0)
                mock_fallback.assert_called_once()

    @patch("django_concurrent_test.runner.validate_environment")
    def test_run_tests_unexpected_exception(self, mock_validate):
        """Test test run with unexpected exception."""
        mock_validate.side_effect = Exception("Unexpected error")

        with patch(
            "django_concurrent_test.runner.get_safe_worker_count"
        ) as mock_get_workers:
            mock_get_workers.return_value = 2

            runner = ConcurrentTestRunner()

            # Mock fallback method
            with patch.object(runner, "_fallback_to_sequential") as mock_fallback:
                mock_fallback.return_value = 0

                result = runner.run_tests(["app1"])

                self.assertEqual(result, 0)
                mock_fallback.assert_called_with(["app1"])


if __name__ == "__main__":
    unittest.main()


class PytestPluginGuardTests(TestCase):
    """The --concurrent entry point must apply the production guard too."""

    def test_pytest_plugin_guard_runs_on_concurrent_flag(self):
        """pytest --concurrent never calls run_tests, so it needs its own check.

        On that path pytest-django creates and destroys the test database, so
        without this the guard would not run on the package's first documented
        usage.
        """
        from django_concurrent_test import pytest_plugin

        config = MagicMock()
        config.getoption.side_effect = lambda name, default=None: (
            True if name == "--concurrent" else default
        )

        with patch(
            "django_concurrent_test.pytest_plugin.validate_database_configuration"
        ) as mock_guard:
            pytest_plugin.pytest_configure(config)

        mock_guard.assert_called_once()

    def test_pytest_plugin_refusal_is_a_clean_usage_error(self):
        """A refusal must read as a refusal, not as a pytest INTERNALERROR.

        Letting SecurityException escape pytest_configure makes pytest dump an
        INTERNALERROR traceback, which looks like the plugin crashed rather
        than like the guard doing its job.
        """
        import pytest as _pytest

        from django_concurrent_test import pytest_plugin

        config = MagicMock()
        config.getoption.side_effect = lambda name, default=None: (
            True if name == "--concurrent" else default
        )

        with patch(
            "django_concurrent_test.pytest_plugin.validate_database_configuration",
            side_effect=SecurityException("Production-like database name 'prod_main'"),
        ):
            with self.assertRaises(_pytest.UsageError) as cm:
                pytest_plugin.pytest_configure(config)

        self.assertIn("Production-like database name", str(cm.exception))
