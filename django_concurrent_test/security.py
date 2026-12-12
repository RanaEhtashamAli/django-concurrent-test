"""
Security utilities for django-concurrent-test package.

This module provides security validation, environment checks, and safety
measures to ensure the concurrent testing package operates securely.
"""

import logging
import os
import re
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

import psutil
from django.conf import settings
from django.db import connection

from .exceptions import PermissionException, SecurityException

logger = logging.getLogger(__name__)

# The name of the environment variable Django reads its secret key from. Named
# here rather than inline because bandit's B105 heuristic fires on any string
# assigned near the word "key", and a marker on a dict entry drifts off its
# line the next time Black reformats the dict.
# The name of an environment variable, not a secret. Kept as a constant so
# Black cannot reflow the nosec marker off the line it belongs to, and the
# marker carries no trailing prose: bandit parses words after the test id as
# further test ids and warns about each one.
_SECRET_KEY_ENV_VAR = "DJANGO_SECRET_KEY"  # nosec B105

# Environment variable names
ENV_VARS = {
    "ENABLE_CONCURRENT": "DJANGO_ENABLE_CONCURRENT",
    "WORKER_COUNT": "DJANGO_TEST_WORKERS",
    "TIMEOUT": "DJANGO_TEST_TIMEOUT",
    "BENCHMARK": "DJANGO_TEST_BENCHMARK",
    "TELEMETRY": "DJANGO_TEST_TELEMETRY",
    "DEBUG": "DJANGO_DEBUG",
    "DATABASE_URL": "DATABASE_URL",
    "SECRET_KEY": _SECRET_KEY_ENV_VAR,
    "ALLOW_PRODUCTION_DB": "DJANGO_TEST_ALLOW_PRODUCTION_DB",
}

# Whole words in a database name that mark it as production or
# near-production. Matched exactly against each word of the name.
PRODUCTION_DATABASE_TOKENS = frozenset({"prod", "production", "live", "staging"})


def get_env_var(key: str, default: Any = None, var_type: type = str) -> Any:
    """
    Get environment variable with type conversion and validation.

    Args:
        key: Environment variable key
        default: Default value if not found
        var_type: Type to convert the value to (str, int, bool, float)

    Returns:
        Environment variable value converted to specified type
    """
    value = os.environ.get(key, default)

    if value is None:
        return default

    try:
        if var_type == bool:
            # Handle boolean conversion
            if isinstance(value, str):
                return value.lower() in ("true", "1", "yes", "on")
            return bool(value)
        elif var_type == int:
            return int(value)
        elif var_type == float:
            return float(value)
        else:
            return str(value)
    except (ValueError, TypeError) as e:
        logger.warning(
            f"Failed to convert environment variable {key}={value} to "
            f"{var_type.__name__}: {e}"
        )
        return default


def get_env_bool(key: str, default: bool = False) -> bool:
    """Get boolean environment variable."""
    # get_env_var returns Any because its result type depends on var_type;
    # bool() re-asserts here what passing bool already guarantees, rather
    # than casting and hoping.
    return bool(get_env_var(key, default, bool))


def get_env_int(key: str, default: int = 0) -> int:
    """Get integer environment variable."""
    return int(get_env_var(key, default, int))


def get_env_float(key: str, default: float = 0.0) -> float:
    """Get float environment variable."""
    return float(get_env_var(key, default, float))


def get_env_str(key: str, default: str = "") -> str:
    """Get string environment variable."""
    return str(get_env_var(key, default, str))


def is_production_database(name: Optional[str]) -> bool:
    """
    Report whether a database name looks like production or near-production.

    This is a name heuristic, not a guarantee: it exists to catch an obvious
    mistake, not to prove a database is disposable.  The ``test`` exemption is
    checked first, so a name carrying both signals (``prod_test``) counts as a
    test database -- a predictable rule beats a clever one when the
    consequence is refusing to run at all.

    Args:
        name: Database name to inspect; empty and None are not production.

    Returns:
        True if the name matches a production-like pattern.
    """
    if not name:
        return False

    # Match on whole words, not substrings.  Substring matching was wrong in
    # both directions: it missed the suffix convention ('myapp_prod') and
    # every SQLite path whose production marker sits in a directory, while
    # refusing ordinary names like 'delivery' and 'olive_oil'.  Splitting on
    # non-alphanumerics also splits path separators, so each path component
    # is inspected on its own.
    tokens = [token for token in re.split(r"[^a-z0-9]+", str(name).lower()) if token]

    # Anything a developer has labelled a test database is exempt: 'test',
    # 'tests' and 'testing' qualify, but 'latest' and 'contest' do not.
    if any(token.startswith("test") for token in tokens):
        return False

    # Exact words only.  Prefix matching here would refuse 'product_catalog'
    # for starting with 'prod', which is the kind of false alarm that gets the
    # whole guard switched off.
    return any(token in PRODUCTION_DATABASE_TOKENS for token in tokens)


def validate_database_configuration() -> None:
    """
    Refuse to run concurrently against a production-like database.

    This runner clones databases and drops them again, so it must only ever be
    aimed at disposable ones.  Every alias in ``settings.DATABASES`` is
    checked, ``TEST['NAME']`` first because that is the database Django
    actually creates and destroys, then ``NAME``, which being production-like
    means the run is misaimed even though Django would not touch it.

    Aliases configured with ``TEST['MIRROR']`` are skipped: Django neither
    creates nor destroys a mirrored database.

    Set DJANGO_TEST_ALLOW_PRODUCTION_DB=True to override, which is logged.

    Raises:
        SecurityException: If a production-like database name is configured.
    """
    allow_production = get_env_bool(ENV_VARS["ALLOW_PRODUCTION_DB"], False)
    bypassed = False

    for alias, config in settings.DATABASES.items():
        test_config = config.get("TEST") or {}

        # Django does not create or destroy a mirrored database.
        if test_config.get("MIRROR"):
            logger.debug(f"Skipping mirrored database alias '{alias}'")
            continue

        candidates = (
            ("TEST['NAME']", test_config.get("NAME")),
            ("NAME", config.get("NAME")),
        )

        for setting_name, value in candidates:
            if not is_production_database(value):
                continue

            description = (
                f"Production-like database name {value!r} configured as "
                f"{setting_name} for database alias '{alias}'"
            )

            if allow_production:
                logger.warning(
                    f"{description}; continuing because "
                    f"{ENV_VARS['ALLOW_PRODUCTION_DB']} is set"
                )
                bypassed = True
                break

            raise SecurityException(
                f"{description}. Concurrent testing clones and drops "
                f"databases, so it refuses to run against one. Point the "
                f"tests at a disposable database, or set "
                f"{ENV_VARS['ALLOW_PRODUCTION_DB']}=True to override."
            )

    if not bypassed:
        logger.debug("Database configuration validation passed")


def validate_environment() -> None:
    """
    Validate the environment for concurrent testing.

    Checks worker count limits and timeout range only.
    Does NOT require DATABASE_URL or DJANGO_SECRET_KEY — those are not
    standard Django env vars and would block every standard project.

    Raises:
        SecurityException: If environment validation fails
    """
    logger.info("Validating environment for concurrent testing")

    # Validate worker count if explicitly configured
    worker_count = get_env_int(ENV_VARS["WORKER_COUNT"], 0)
    if worker_count > 0:
        max_workers = get_safe_worker_count()
        if worker_count > max_workers:
            raise SecurityException(
                f"Worker count {worker_count} exceeds maximum safe limit {max_workers}"
            )

    # Validate timeout
    timeout = get_env_int(ENV_VARS["TIMEOUT"], 300)
    if timeout <= 0 or timeout > 3600:
        raise SecurityException(
            f"Invalid timeout value: {timeout} (must be 1-3600 seconds)"
        )

    logger.info("Environment validation passed")


def usable_cpu_count() -> int:
    """
    Number of CPUs this process may actually run on.

    Deliberately not `psutil.cpu_count(logical=False)`. Physical-core counts
    are the wrong basis twice over:

    - In a VM or container the physical topology is usually not exposed, so
      the call reports 1 however many vCPUs were allocated. Every 2-vCPU CI
      runner looked like a single-core machine.
    - Test workers spend most of their life blocked on the database, so
      hyperthreads are real parallelism for this workload. Django's own
      ``--parallel`` and pytest-xdist's ``-n auto`` both count logical CPUs.

    ``os.sched_getaffinity`` is preferred where it exists because it is the
    only one of these that respects a cgroup CPU limit or ``taskset``, which
    is how container runtimes actually restrict a process.

    Returns:
        CPU count available to this process, at least 1
    """
    try:
        # Linux only; respects cgroups and CPU affinity masks.
        return max(1, len(os.sched_getaffinity(0)))
    except AttributeError:
        pass

    try:
        count = psutil.cpu_count(logical=True)
        if count:
            return max(1, int(count))
    except Exception as e:  # pragma: no cover - the os.cpu_count path covers it
        logger.debug(f"psutil could not report a CPU count: {e}")

    return max(1, os.cpu_count() or 1)


def get_safe_worker_count() -> int:
    """
    Calculate a safe number of worker processes.

    This function determines the maximum number of worker processes
    that can be safely used based on system resources and security limits.

    Returns:
        Maximum safe worker count
    """
    try:
        cpu_count = usable_cpu_count()

        # Get available memory
        memory = psutil.virtual_memory()
        memory_gb = memory.available / (1024**3)

        # Calculate based on memory (assume 512MB per worker)
        memory_based_workers = max(1, int(memory_gb / 0.5))

        # Calculate based on CPU, keeping roughly a quarter of the machine in
        # reserve. The floor matters: int(2 * 0.75) is 1, so without it a
        # two-CPU machine was told to run a single worker -- which makes this
        # package do nothing at all on the most common CI runner size.
        cpu_based_workers = max(1, int(cpu_count * 0.75))
        if cpu_count >= 2:
            cpu_based_workers = max(2, cpu_based_workers)

        # Take the minimum to be safe
        safe_workers = min(memory_based_workers, cpu_based_workers)

        # Apply hard limits
        max_workers = min(safe_workers, 16)  # Absolute maximum
        min_workers = max(max_workers, 1)  # At least 1

        logger.info(
            f"Calculated safe worker count: {min_workers} (CPU: {cpu_count}, Memory: "
            f"{memory_gb:.1f}GB)"
        )
        return min_workers

    except Exception as e:
        logger.warning(f"Failed to calculate worker count: {e}, using default")
        return 4


def check_telemetry_disabled() -> None:
    """
    Ensure telemetry is disabled for security.

    Raises:
        SecurityException: If telemetry is enabled
    """
    telemetry_enabled = get_env_bool(ENV_VARS["TELEMETRY"], False)

    if telemetry_enabled:
        raise SecurityException(
            "Telemetry is enabled - this package does not collect telemetry data"
        )

    logger.debug("Telemetry check passed")


def validate_database_config() -> None:
    """
    Validate database configuration for concurrent testing.

    Raises:
        SecurityException: If database configuration is invalid
    """
    database_url = get_env_str(ENV_VARS["DATABASE_URL"])

    if not database_url:
        raise SecurityException("Database URL is not configured")

    # Check for supported database backends
    supported_backends = ["postgresql", "mysql", "sqlite"]
    backend_found = any(
        backend in database_url.lower() for backend in supported_backends
    )

    if not backend_found:
        raise SecurityException(f"Unsupported database backend in URL: {database_url}")

    logger.info("Database configuration validation passed")


def check_system_resources() -> Dict[str, Any]:
    """
    Check system resources for concurrent testing.

    Returns:
        Dictionary containing resource information
    """
    try:
        # CPU information
        cpu_count = psutil.cpu_count(logical=False) or 1
        cpu_percent = psutil.cpu_percent(interval=1)

        # Memory information
        memory = psutil.virtual_memory()
        memory_available_gb = memory.available / (1024**3)
        memory_total_gb = memory.total / (1024**3)

        # Disk information
        disk = psutil.disk_usage("/")
        disk_free_gb = disk.free / (1024**3)

        resources = {
            "cpu_count": cpu_count,
            "cpu_percent": cpu_percent,
            "memory_available_gb": memory_available_gb,
            "memory_total_gb": memory_total_gb,
            "disk_free_gb": disk_free_gb,
            "safe_worker_count": get_safe_worker_count(),
        }

        logger.info(f"System resources: {resources}")
        return resources

    except Exception as e:
        logger.warning(f"Failed to check system resources: {e}")
        return {}


def validate_file_permissions(path: str) -> None:
    """
    Validate file permissions for security.

    Args:
        path: File path to validate

    Raises:
        SecurityException: If file permissions are unsafe
    """
    try:
        if not os.path.exists(path):
            return

        # Check if file is writable by others
        stat_info = os.stat(path)
        mode = stat_info.st_mode

        # Check for world-writable files
        if mode & 0o002:  # World writable
            raise SecurityException(
                f"Unsafe file permissions on {path}: world writable"
            )

        # Check for group writable files (warn only)
        if mode & 0o020:  # Group writable
            logger.warning(f"Group writable file: {path}")

    except Exception as e:
        logger.warning(f"Failed to validate file permissions for {path}: {e}")


@contextmanager
def security_context() -> Iterator[None]:
    """
    Context manager for security validation.

    This context manager performs security checks and provides
    a secure environment for concurrent testing operations.

    Yields:
        None
    """
    try:
        # Perform security validations
        validate_environment()
        check_telemetry_disabled()
        validate_database_config()

        # Check system resources
        check_system_resources()

        logger.info("Security context activated")
        yield

    except Exception as e:
        logger.error(f"Security validation failed: {e}")
        raise
    finally:
        logger.info("Security context deactivated")


def sanitize_log_output(text: str) -> str:
    """
    Sanitize log output to remove sensitive information.

    Args:
        text: Text to sanitize

    Returns:
        Sanitized text
    """
    # Remove potential secrets.  The key name is captured so the replacement's
    # \1 has a group to refer to; without the parentheses every substitution
    # raised re.error: invalid group reference 1.
    sensitive_patterns = [
        r"(password)[=:]\s*\S+",
        r"(secret)[=:]\s*\S+",
        r"(api_key)[=:]\s*\S+",
        r"(key)[=:]\s*\S+",
        r"(token)[=:]\s*\S+",
    ]

    sanitized = text

    for pattern in sensitive_patterns:
        sanitized = re.sub(pattern, r"\1=***", sanitized, flags=re.IGNORECASE)

    return sanitized


def sanitize_database_name(name: str) -> str:
    """
    Sanitize a database name to prevent SQL injection and invalid identifiers.

    Allows only alphanumeric characters and underscores, truncated to 63
    characters (PostgreSQL max identifier length).
    """
    sanitized = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    if sanitized and sanitized[0].isdigit():
        sanitized = "_" + sanitized
    return sanitized[:63]


# A database or table name that is safe to interpolate into SQL. Identifiers
# cannot be bound as parameters, so a name reaching CREATE DATABASE or DROP
# DATABASE has to be checked instead.
_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# PostgreSQL's NAMEDATALEN limit.
MAX_IDENTIFIER_LENGTH = 63


def assert_safe_identifier(name: str, what: str = "identifier") -> str:
    """
    Check a name that is about to be interpolated into SQL as an identifier.

    sanitize_database_name() rewrites a name at the point it is generated.
    This is the complementary check at the point the name reaches SQL, where
    a path that never called the sanitizer -- several read the name straight
    out of ``settings.DATABASES`` -- would otherwise go through unexamined.
    It raises rather than rewriting, because silently altering the name a
    caller asked to drop is its own kind of surprise.

    Args:
        name: The identifier to check
        what: What the identifier names, for the error message

    Returns:
        The name, unchanged, if it is safe to interpolate

    Raises:
        SecurityException: If the name is not a plain SQL identifier
    """
    if not isinstance(name, str) or not _SAFE_IDENTIFIER.match(name):
        raise SecurityException(
            f"Refusing to use {name!r} as a {what}: only letters, digits and "
            "underscores are allowed, and it may not start with a digit. "
            "This name would be interpolated into SQL directly, because an "
            "identifier cannot be passed as a bound parameter."
        )
    if len(name) > MAX_IDENTIFIER_LENGTH:
        raise SecurityException(
            f"Refusing to use a {what} of {len(name)} characters "
            f"({name!r}); the limit is {MAX_IDENTIFIER_LENGTH}."
        )
    return name


def get_safe_worker_database_name(base_name: str, worker_id: int) -> str:
    """
    Generate a safe, unique database name for a test worker.

    Args:
        base_name: The base database name
        worker_id: The worker's integer ID

    Returns:
        A sanitized database name like ``{base}_worker_{id}``
    """
    return f"{sanitize_database_name(base_name)}_worker_{worker_id}"


def validate_database_permissions() -> None:
    """
    Validate that the current database user has sufficient privileges to
    create and drop databases.

    Raises:
        PermissionException: If the user lacks CREATE DATABASE rights.
    """
    try:
        vendor = connection.vendor
        if vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT has_database_privilege(current_user, current_database(), "
                    "'CREATE')"
                )
                result = cursor.fetchone()
                if not result or not result[0]:
                    raise PermissionException(
                        "Current PostgreSQL user lacks CREATE DATABASE privilege"
                    )
        elif vendor == "mysql":
            with connection.cursor() as cursor:
                cursor.execute("SHOW GRANTS FOR CURRENT_USER()")
                grants = " ".join(str(row) for row in cursor.fetchall())
                if "CREATE" not in grants and "ALL" not in grants:
                    raise PermissionException(
                        "Current MySQL user lacks CREATE privilege"
                    )
        # SQLite — no permission model, always allowed
    except PermissionException:
        raise
    except Exception as e:
        logger.warning(f"Could not validate database permissions: {e}")
