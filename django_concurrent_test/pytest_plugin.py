"""
Pytest plugin for django-concurrent-test package.
"""

import json
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Generator

import pytest

from . import __version__
from .exceptions import (
    SecurityException,
    TestTimeoutException,
)
from .security import validate_database_configuration
from .timing_utils import (
    export_timings_to_csv,
    import_timings_from_csv,
    load_timings,
    save_timings,
)

# Configure logging for concurrent tests
logger = logging.getLogger(__name__)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add command-line options for concurrent testing."""
    group = parser.getgroup("concurrent", "Concurrent testing options")

    group.addoption(
        "--concurrent",
        action="store_true",
        default=False,
        help="Enable concurrent test execution",
    )

    group.addoption(
        "--workers",
        type=int,
        default=None,
        help="Number of worker processes (default: auto-detect)",
    )

    group.addoption(
        "--timeout",
        type=int,
        default=300,
        help="Global timeout in seconds for all tests (default: 300)",
    )

    group.addoption(
        "--test-timeout",
        type=int,
        default=60,
        help="Timeout in seconds for individual tests (default: 60)",
    )

    group.addoption(
        "--worker-timeout",
        type=int,
        default=120,
        help="Timeout in seconds for worker processes (default: 120)",
    )

    group.addoption(
        "--export-timings",
        type=str,
        default=None,
        help="Export test timings to JSON file",
    )

    group.addoption(
        "--import-timings",
        type=str,
        default=None,
        help="Import test timings from JSON file",
    )

    group.addoption(
        "--export-timings-csv",
        type=str,
        default=None,
        help="Export test timings to CSV file",
    )

    group.addoption(
        "--import-timings-csv",
        type=str,
        default=None,
        help="Import test timings from CSV file",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Configure pytest for concurrent testing."""
    try:
        concurrent = config.getoption("--concurrent", default=False)
    except ValueError:
        concurrent = False

    if concurrent:
        # This path never calls ConcurrentTestRunner.run_tests -- pytest-django
        # creates and destroys the test database itself -- so the production
        # guard has to be applied here as well, or the package's first
        # documented usage would be unguarded.
        #
        # Re-raised as UsageError: an exception escaping pytest_configure makes
        # pytest print an INTERNALERROR traceback, which reads as a crash in
        # this plugin rather than as a deliberate refusal.
        try:
            validate_database_configuration()
        except SecurityException as exc:
            raise pytest.UsageError(str(exc)) from exc

        # Auto-set the env var so ConcurrentTestRunner knows to run concurrently
        os.environ.setdefault("DJANGO_ENABLE_CONCURRENT", "True")

        workers = config.getoption("--workers", default=None)
        if workers:
            os.environ["DJANGO_TEST_WORKERS"] = str(workers)

        timeout = config.getoption("--timeout", default=None)
        if timeout:
            os.environ["DJANGO_TEST_TIMEOUT"] = str(timeout)

        # Register the timing-collection plugin
        config.pluginmanager.register(
            ConcurrentTestPlugin(config), "concurrent_test_plugin"
        )

        # Set up logging
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [CONCURRENT] %(levelname)s: %(message)s",
        )


def pytest_sessionstart(session: pytest.Session) -> None:
    """Handle session start for concurrent testing."""
    try:
        concurrent = session.config.getoption("--concurrent", default=False)
    except ValueError:
        concurrent = False

    if concurrent:
        logger.info("Starting concurrent test session")

        # Import timings if specified
        import_timings_path = session.config.getoption("--import-timings", default=None)
        if import_timings_path:
            try:
                timings = load_timings(import_timings_path)
                logger.info(
                    f"Imported {len(timings)} timing records from {import_timings_path}"
                )
            except Exception as e:
                logger.warning(
                    f"Failed to import timings from {import_timings_path}: {e}"
                )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Handle session finish for concurrent testing."""
    try:
        concurrent = session.config.getoption("--concurrent", default=False)
    except ValueError:
        concurrent = False

    if concurrent:
        logger.info("Finishing concurrent test session")

        # Export timings if specified
        export_timings_path = session.config.getoption("--export-timings", default=None)
        if export_timings_path:
            try:
                # Get timings from the plugin if available
                plugin = session.config.pluginmanager.get_plugin(
                    "concurrent_test_plugin"
                )
                timings = getattr(plugin, "timings", None)
                if timings:
                    save_timings(timings, export_timings_path)
                    logger.info(
                        f"Exported {len(timings)} timing records to "
                        f"{export_timings_path}"
                    )
            except Exception as e:
                logger.warning(
                    f"Failed to export timings to {export_timings_path}: {e}"
                )

        # Export CSV timings if specified
        export_csv_path = session.config.getoption("--export-timings-csv", default=None)
        if export_csv_path:
            try:
                plugin = session.config.pluginmanager.get_plugin(
                    "concurrent_test_plugin"
                )
                timings = getattr(plugin, "timings", None)
                if timings:
                    export_timings_to_csv(timings, export_csv_path)
                    logger.info(
                        f"Exported {len(timings)} timing records to CSV "
                        f"{export_csv_path}"
                    )
            except Exception as e:
                logger.warning(
                    f"Failed to export CSV timings to {export_csv_path}: {e}"
                )


class ConcurrentTestPlugin:
    """
    Pytest plugin for concurrent test timing collection.

    This plugin no longer intercepts test execution (which would break
    pytest-django's class-level DB setup). Instead it hooks into the
    report phase to collect per-test timing and status information.
    """

    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.timings: Dict[str, Any] = {}
        self._lock = threading.Lock()

        import_csv_path = config.getoption("--import-timings-csv", default=None)
        if import_csv_path:
            try:
                csv_timings = import_timings_from_csv(import_csv_path)
                self.timings.update(csv_timings)
                logger.info(
                    f"Imported {len(csv_timings)} timing records from CSV "
                    f"{import_csv_path}"
                )
            except Exception as e:
                logger.warning(f"Failed to import CSV timings: {e}")

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(
        self, item: pytest.Item, call: pytest.CallInfo
    ) -> Generator[None, Any, None]:
        """Collect per-test timing after each test call phase completes."""
        outcome = yield
        if call.when == "call":
            report = outcome.get_result()
            # pytest sets report.duration; fall back to call timestamps if present
            duration = getattr(report, "duration", 0) or 0
            status = (
                "passed"
                if report.passed
                else ("failed" if report.failed else "skipped")
            )
            with self._lock:
                self.timings[item.nodeid] = {
                    "duration": duration,
                    "status": status,
                    "timestamp": time.time(),
                }


def _execute_test_with_timeout(
    test_func: Callable[[], Any], timeout_seconds: float
) -> float:
    """Execute a test function with a timeout using threading."""
    result: Dict[str, Any] = {"success": False, "error": None, "duration": 0.0}

    def run_test() -> None:
        try:
            start_time = time.time()
            test_func()
            result["duration"] = time.time() - start_time
            result["success"] = True
        except Exception as e:
            result["error"] = str(e)

    thread = threading.Thread(target=run_test)
    thread.daemon = True
    thread.start()
    thread.join(timeout=timeout_seconds)

    if thread.is_alive():
        raise TestTimeoutException(f"Test timed out after {timeout_seconds} seconds")

    if not result["success"]:
        raise Exception(result["error"])

    return float(result["duration"])


def _get_worker_log_prefix(worker_id: int, database_name: str) -> str:
    """Generate a consistent log prefix for worker identification."""
    return f"[WORKER-{worker_id:02d}:{database_name}]"


def _log_worker_start(worker_id: int, database_name: str, test_count: int) -> None:
    """Log worker startup information."""
    logger.info(
        f"{_get_worker_log_prefix(worker_id, database_name)} Starting with "
        f"{test_count} tests"
    )


def _log_worker_complete(
    worker_id: int, database_name: str, completed_tests: int, total_duration: float
) -> None:
    """Log worker completion information."""
    logger.info(
        f"{_get_worker_log_prefix(worker_id, database_name)} Completed "
        f"{completed_tests} tests in {total_duration:.2f}s"
    )


def _log_test_result(
    worker_id: int, database_name: str, test_name: str, duration: float, status: str
) -> None:
    """Log individual test results."""
    logger.info(
        f"{_get_worker_log_prefix(worker_id, database_name)} {test_name}: {status} "
        f"({duration:.2f}s)"
    )


def _generate_benchmark_json(timings: Dict[str, Any], output_path: str) -> None:
    """Generate benchmark JSON output with detailed statistics."""
    if not timings:
        logger.warning("No timing data available for benchmark output")
        return

    # Calculate statistics
    durations = [t["duration"] for t in timings.values() if "duration" in t]

    if not durations:
        logger.warning("No valid duration data for benchmark statistics")
        return

    benchmark_data = {
        "summary": {
            "total_tests": len(timings),
            "passed_tests": len(
                [t for t in timings.values() if t.get("status") == "passed"]
            ),
            "failed_tests": len(
                [t for t in timings.values() if t.get("status") == "failed"]
            ),
            "timeout_tests": len(
                [t for t in timings.values() if t.get("status") == "timeout"]
            ),
            "total_duration": sum(durations),
            "average_duration": sum(durations) / len(durations),
            "min_duration": min(durations),
            "max_duration": max(durations),
            "median_duration": sorted(durations)[len(durations) // 2],
        },
        "tests": timings,
        "metadata": {"generated_at": time.time(), "version": __version__},
    }

    try:
        with open(output_path, "w") as f:
            json.dump(benchmark_data, f, indent=2)
        logger.info(f"Benchmark data exported to {output_path}")
    except Exception as e:
        logger.error(f"Failed to export benchmark data: {e}")
