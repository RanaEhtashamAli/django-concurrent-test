"""
Database utilities for django-concurrent-test package.

This module provides thread-safe database cloning with template caching,
connection pooling, and batch operations for optimal performance in
concurrent testing scenarios.
"""

import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

from django.db import connection, connections

from .exceptions import (
    DatabaseCloneException,
    UnsupportedDatabase,
)
from .security import (
    assert_safe_identifier,
    get_safe_worker_database_name,
    validate_database_permissions,
)

logger = logging.getLogger(__name__)


def generate_template_fingerprint(connection: Any) -> str:
    """Fingerprint the current schema so cached templates can be invalidated.

    The template database is only reusable while the schema it was cloned from
    is unchanged; after a new migration it is stale.  Hashing the live column
    layout gives a cheap version marker to compare against.

    Returns:
        A 32 character MD5 hex digest of the connection's table/column layout.
    """
    import hashlib

    vendor = getattr(connection, "vendor", "")

    # information_schema covers PostgreSQL and MySQL; SQLite needs its own
    # catalog query.
    if vendor == "sqlite":
        query = (
            "SELECT m.name, p.name, p.type "
            "FROM sqlite_master m "
            "JOIN pragma_table_info(m.name) p "
            "WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite_%' "
            "ORDER BY m.name, p.name"
        )
    else:
        query = (
            "SELECT table_name, column_name, data_type "
            "FROM information_schema.columns "
            "WHERE table_schema = DATABASE_SCHEMA_PLACEHOLDER "
            "ORDER BY table_name, column_name"
        )
        if vendor == "mysql":
            query = query.replace("DATABASE_SCHEMA_PLACEHOLDER", "DATABASE()")
        else:
            query = query.replace("DATABASE_SCHEMA_PLACEHOLDER", "'public'")

    try:
        with connection.cursor() as cursor:
            cursor.execute(query)
            rows = cursor.fetchall()
    except Exception as e:
        # A fingerprint we cannot compute must not be allowed to silently
        # match a cached one, so fall back to a value that never repeats.
        logger.warning(f"Failed to fingerprint schema, treating template as stale: {e}")
        return hashlib.sha256(f"unfingerprintable-{time.time()}".encode()).hexdigest()

    # sha256, not md5: this is a change-detection fingerprint with no
    # adversary, but md5 needs usedforsecurity=False to survive a
    # FIPS-enabled OpenSSL build, and there is no reason to carry that
    # caveat for a hash of a few hundred rows. Existing cached templates are
    # treated as stale once and rebuilt.
    digest = hashlib.sha256()
    for row in rows:
        digest.update("|".join("" if v is None else str(v) for v in row).encode())
        digest.update(b"\n")

    return digest.hexdigest()


# Thread-safe template cache
_template_cache: Dict[str, str] = {}
_template_cache_lock = threading.Lock()

# Template fingerprinting for cache invalidation
_template_fingerprints: Dict[str, str] = {}
_template_fingerprint_lock = threading.Lock()

# Connection pool for worker databases
_connection_pool: Dict[str, Any] = {}
_connection_pool_lock = threading.Lock()

# Prefix for the Django aliases registered per worker by get_worker_connection.
WORKER_ALIAS_PREFIX = "dct_worker_"


def _unregister_worker_alias(worker_alias: str) -> None:
    """Remove a dynamically registered worker alias from Django.

    Left behind, the alias keeps showing up in django.db.connections, and
    Django's test-database blocker then fails every later TestCase with
    "Database connections to '<alias>' are not allowed in this test".
    """
    try:
        from django.conf import settings as django_settings

        django_settings.DATABASES.pop(worker_alias, None)

        # Evict the cached DatabaseWrapper via the handler, which deletes the
        # attribute off its thread-local store.  Membership-testing
        # connections._connections instead silently did nothing: that object
        # is an asgiref Local and is not iterable, so the TypeError was
        # swallowed below and the wrapper stayed cached -- handing the next
        # clone cycle a connection to the database just dropped.
        try:
            del connections[worker_alias]
        except (AttributeError, KeyError):
            pass  # never cached in this thread
    except Exception as e:
        logger.debug(f"Could not clean up alias {worker_alias}: {e}")


class DatabaseCloner:
    """Base class for database cloning operations."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.vendor = connection.vendor

    def clone_database(self, worker_id: int) -> str:
        """
        Clone database for worker.

        Args:
            worker_id (int): Worker ID

        Returns:
            str: New database name

        Raises:
            DatabaseCloneException: If cloning fails
        """
        raise NotImplementedError

    def drop_database(self, db_name: str) -> None:
        """
        Drop database.

        Args:
            db_name (str): Database name to drop

        Raises:
            DatabaseCloneException: If dropping fails
        """
        raise NotImplementedError

    def database_exists(self, db_name: str) -> bool:
        """
        Check if database exists.

        Args:
            db_name (str): Database name to check

        Returns:
            bool: True if database exists
        """
        raise NotImplementedError


class PostgreSQLCloner(DatabaseCloner):
    """
    PostgreSQL database cloner using CREATE DATABASE ... TEMPLATE.

    This cloner implements template caching and batch operations for efficient
    database cloning in concurrent testing scenarios. It clones from a cached
    template database, whose name carries the schema fingerprint,
    to ensure clean schema cloning without data.
    """

    def __init__(self, connection: Any) -> None:
        super().__init__(connection)
        self._template_db_name: Optional[str] = None
        self._template_created = False

    def _ensure_template_database(self) -> None:
        """
        Ensure template database exists and is properly configured.

        Creates a template database from the base database if it doesn't exist,
        ensuring it has the correct schema without any data. This template is
        cached and reused for all subsequent worker database creation.

        Thread-safe implementation using locks to prevent race conditions
        during template creation. Includes template versioning for cache invalidation.
        """

        db_config = self.connection.settings_dict
        # Checked here rather than trusted: unlike the worker names, which
        # go through get_safe_worker_database_name(), this one is read
        # straight out of settings.DATABASES and is interpolated into
        # CREATE DATABASE and DROP DATABASE below. An identifier cannot be
        # bound as a parameter, so the only defence is to refuse a name
        # that is not a plain identifier.
        base_name = assert_safe_identifier(db_config["NAME"], "database name")
        db_user = db_config.get("USER", "postgres")
        template_key = f"{base_name}_{db_user}"

        # Generate current schema fingerprint
        current_fingerprint = generate_template_fingerprint(self.connection)

        with _template_cache_lock:
            # Check if template exists and version matches
            if template_key in _template_cache:
                cached_fingerprint = _template_fingerprints.get(template_key)

                # If fingerprint matches, use cached template
                if cached_fingerprint == current_fingerprint:
                    self._template_db_name = _template_cache[template_key]
                    logger.debug(
                        f"Using cached template {self._template_db_name} (fingerprint: "
                        f"{current_fingerprint[:8]})"
                    )
                    return
                else:
                    # Template version mismatch, refresh template
                    logger.info(
                        f"Template version mismatch, refreshing template (old: "
                        f"{cached_fingerprint[:8] if cached_fingerprint else 'none'}"
                        f", new: {current_fingerprint[:8]})"
                    )
                    self._refresh_template(template_key)

            # The fingerprint goes in the name, so the schema version is
            # recorded server-side rather than only in this process.  With a
            # fixed name, a fresh run found an empty cache, skipped the
            # fingerprint comparison entirely, and reused whatever template
            # the previous run had left behind -- so every worker cloned a
            # pre-migration schema and the suite failed on missing columns.
            template_db_name = f"{base_name}_template_{current_fingerprint[:8]}"

            try:
                with self.connection.cursor() as cursor:
                    # Check if template already exists
                    if not self.database_exists(template_db_name):
                        logger.info(f"Creating template database: {template_db_name}")

                        # Create template from base database
                        cursor.execute(
                            f"CREATE DATABASE {template_db_name} "
                            f"TEMPLATE {base_name} WITH OWNER {db_user}"
                        )

                        # Deliberately not flagged datistemplate: the flag is
                        # not needed to clone from a database, it requires
                        # superuser rights most CI roles lack, and PostgreSQL
                        # refuses DROP DATABASE on a template, which made a
                        # stale template unremovable.
                        logger.info(
                            f"Template database {template_db_name} created successfully"
                        )
                    else:
                        logger.info(
                            f"Using existing template database: {template_db_name}"
                        )

                    # Cache the template database name and fingerprint
                    _template_cache[template_key] = template_db_name
                    _template_fingerprints[template_key] = current_fingerprint
                    self._template_db_name = template_db_name

            except Exception as e:
                raise DatabaseCloneException(
                    f"Failed to create template database: {e}"
                ) from e

    def _refresh_template(self, template_key: str) -> None:
        """
        Refresh template database when schema changes.

        Args:
            template_key (str): Template cache key
        """

        try:
            # Drop existing template
            if self._template_db_name and self.database_exists(self._template_db_name):
                self.drop_database(self._template_db_name)
                logger.info(f"Dropped outdated template: {self._template_db_name}")

            # Clear cache entries
            if template_key in _template_cache:
                del _template_cache[template_key]
            if template_key in _template_fingerprints:
                del _template_fingerprints[template_key]

            # Reset template state
            self._template_db_name = None
            self._template_created = False

            logger.info("Template cache cleared, will recreate on next use")

        except Exception as e:
            logger.warning(f"Failed to refresh template: {e}")
            # Continue with template creation

    def clone_database(self, worker_id: int) -> str:
        """
        Clone PostgreSQL database from the cached template database.

        Uses a cached template database to create worker databases efficiently.
        The template is created once and reused for all subsequent workers,
        ensuring consistent schema and optimal performance.

        Args:
            worker_id (int): Worker ID

        Returns:
            str: New database name

        Raises:
            DatabaseCloneException: If cloning fails
        """
        # Ensure template database exists
        self._ensure_template_database()

        # Generate safe worker database name
        worker_db_name = get_safe_worker_database_name(
            self.connection.settings_dict["NAME"], worker_id
        )

        try:
            with self.connection.cursor() as cursor:
                # Check if worker database already exists
                if self.database_exists(worker_db_name):
                    logger.warning(
                        f"Database {worker_db_name} already exists, dropping it"
                    )
                    self.drop_database(worker_db_name)

                # Clone straight from our template database.  Postgres copies
                # the whole schema this way; the previous two-step version
                # created an empty DB from template0 and then called
                # pg_restore_schema(), which is not a PostgreSQL function and
                # left every worker database without a schema.
                cursor.execute(
                    f"CREATE DATABASE {worker_db_name} "
                    f"TEMPLATE {self._template_db_name}"
                )

                logger.info(f"Created PostgreSQL database: {worker_db_name}")
                return worker_db_name

        except Exception as e:
            raise DatabaseCloneException(
                f"Failed to clone PostgreSQL database: {e}"
            ) from e

    def clone_databases_batch(self, worker_ids: List[int]) -> List[str]:
        """
        Clone multiple databases in a single transaction for optimal performance.

        This method creates multiple worker databases in a single transaction,
        reducing overhead and improving performance for concurrent testing.

        Args:
            worker_ids (List[int]): List of worker IDs

        Returns:
            List[str]: List of created database names

        Raises:
            DatabaseCloneException: If batch cloning fails
        """
        # Ensure template database exists
        self._ensure_template_database()

        # Generate all database names
        db_names = [
            get_safe_worker_database_name(
                self.connection.settings_dict["NAME"], worker_id
            )
            for worker_id in worker_ids
        ]

        # PostgreSQL refuses CREATE DATABASE inside a transaction block, so
        # these cannot be batched atomically.  Created databases are tracked
        # and dropped on failure to get the same all-or-nothing outcome.
        created: List[str] = []
        try:
            with self.connection.cursor() as cursor:
                for db_name in db_names:
                    # Check if database already exists
                    if self.database_exists(db_name):
                        logger.warning(
                            f"Database {db_name} already exists, dropping it"
                        )
                        self.drop_database(db_name)

                    cursor.execute(
                        f"CREATE DATABASE {db_name} "
                        f"TEMPLATE {self._template_db_name}"
                    )
                    created.append(db_name)

            logger.info(f"Created {len(db_names)} PostgreSQL databases in batch")
            return db_names

        except Exception as e:
            for db_name in created:
                try:
                    self.drop_database(db_name)
                except Exception as cleanup_error:
                    logger.warning(
                        f"Failed to clean up {db_name} after batch failure: "
                        f"{cleanup_error}"
                    )
            raise DatabaseCloneException(
                f"Failed to clone PostgreSQL databases in batch: {e}"
            ) from e

    def drop_database(self, db_name: str) -> None:
        """
        Drop PostgreSQL database.

        Args:
            db_name (str): Database name to drop

        Raises:
            DatabaseCloneException: If dropping fails
        """
        # self.connection, not the global: during a concurrent run
        # connections['default'] is swapped per worker thread, so the global
        # can point at a different database than this cloner was built for.
        try:
            with self.connection.cursor() as cursor:
                # Terminate connections to the database
                # datname is a value, not an identifier, so it binds.
                cursor.execute(
                    "SELECT pg_terminate_backend(pid) "
                    "FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    [db_name],
                )

                # Drop the database
                cursor.execute(
                    f"DROP DATABASE IF EXISTS "
                    f"{assert_safe_identifier(db_name, 'database name')}"
                )
                logger.info(f"Dropped PostgreSQL database: {db_name}")

        except Exception as e:
            raise DatabaseCloneException(
                f"Failed to drop PostgreSQL database {db_name}: {e}"
            ) from e

    def database_exists(self, db_name: str) -> bool:
        """
        Check if PostgreSQL database exists.

        Args:
            db_name (str): Database name to check

        Returns:
            bool: True if database exists
        """
        # self.connection, not the global: during a concurrent run
        # connections['default'] is swapped per worker thread, so the global
        # can point at a different database than this cloner was built for.
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM pg_database WHERE datname = %s", [db_name]
                )
                return cursor.fetchone() is not None
        except Exception:
            return False


class SQLiteCloner(DatabaseCloner):
    """
    SQLite database cloner using Python's built-in sqlite3.backup() API.
    Works with both file-based and in-memory SQLite databases.
    Each worker gets its own temp file copy of the test database.
    """

    def clone_database(self, worker_id: int) -> str:
        import sqlite3
        import tempfile

        fd, worker_db = tempfile.mkstemp(
            suffix=f"_worker_{worker_id}.db", prefix="dct_sqlite_"
        )
        os.close(fd)

        try:
            self.connection.ensure_connection()
            source = self.connection.connection  # underlying sqlite3.Connection
            target = sqlite3.connect(worker_db)
            source.backup(target)
            target.close()
            logger.info(f"Created SQLite worker database: {worker_db}")
            return worker_db
        except Exception as e:
            if os.path.exists(worker_db):
                os.remove(worker_db)
            raise DatabaseCloneException(
                f"Failed to clone SQLite database for worker {worker_id}: {e}"
            ) from e

    def clone_databases_batch(self, worker_ids: List[int]) -> List[str]:
        created = []
        try:
            for worker_id in worker_ids:
                created.append(self.clone_database(worker_id))
            return created
        except Exception:
            for path in created:
                self.drop_database(path)
            raise

    def drop_database(self, db_name: str) -> None:

        try:
            if os.path.exists(db_name):
                os.remove(db_name)
                logger.info(f"Removed SQLite worker database: {db_name}")
        except Exception as e:
            logger.warning(f"Failed to remove SQLite database {db_name}: {e}")

    def database_exists(self, db_name: str) -> bool:

        return os.path.exists(db_name)


class MySQLCloner(DatabaseCloner):
    """
    MySQL database cloner using CREATE TABLE ... LIKE schema replication.

    This cloner implements template caching and batch operations for efficient
    database cloning in concurrent testing scenarios. It uses CREATE TABLE
    ... LIKE to
    ensure clean schema cloning without data.
    """

    def __init__(self, connection: Any) -> None:
        super().__init__(connection)
        self._template_db_name: Optional[str] = None
        self._template_created = False

    def _ensure_template_database(self) -> None:
        """
        Ensure template database exists and is properly configured.

        Creates a template database from the base database if it doesn't exist,
        ensuring it has the correct schema without any data. This template is
        cached and reused for all subsequent worker database creation.

        Thread-safe implementation using locks to prevent race conditions
        during template creation.
        """

        db_config = self.connection.settings_dict
        # See the PostgreSQL cloner: read from settings, interpolated into
        # SQL as an identifier, so it is checked at the point it is read.
        base_name = assert_safe_identifier(db_config["NAME"], "database name")
        template_key = f"{base_name}_mysql"

        with _template_cache_lock:
            if template_key in _template_cache:
                self._template_db_name = _template_cache[template_key]
                return

            # Create template database name
            template_db_name = f"{base_name}_template"

            try:
                with self.connection.cursor() as cursor:
                    # Check if template already exists
                    if not self.database_exists(template_db_name):
                        logger.info(
                            f"Creating MySQL template database: {template_db_name}"
                        )

                        # Create template database
                        cursor.execute(f"CREATE DATABASE {template_db_name}")

                        # Get all tables from base database
                        cursor.execute(
                            "SELECT table_name FROM information_schema.tables "
                            "WHERE table_schema = %s",
                            [base_name],
                        )
                        tables = [row[0] for row in cursor.fetchall()]

                        # CREATE TABLE ... LIKE copies structure without rows
                        for table in tables:
                            cursor.execute(
                                f"CREATE TABLE {template_db_name}.{table} "
                                f"LIKE {base_name}.{table}"
                            )

                        logger.info(
                            f"MySQL template database {template_db_name} created "
                            f"successfully"
                        )
                    else:
                        logger.info(
                            f"Using existing MySQL template database: "
                            f"{template_db_name}"
                        )

                    # Cache the template database name
                    _template_cache[template_key] = template_db_name
                    self._template_db_name = template_db_name

            except Exception as e:
                raise DatabaseCloneException(
                    f"Failed to create MySQL template database: {e}"
                ) from e

    def clone_database(self, worker_id: int) -> str:
        """
        Clone MySQL database using CREATE TABLE ... LIKE schema replication.

        Uses a cached template database to create worker databases efficiently.
        The template is created once and reused for all subsequent workers,
        ensuring consistent schema and optimal performance.

        Args:
            worker_id (int): Worker ID

        Returns:
            str: New database name

        Raises:
            DatabaseCloneException: If cloning fails
        """
        # Ensure template database exists
        self._ensure_template_database()

        # Generate safe worker database name
        worker_db_name = get_safe_worker_database_name(
            self.connection.settings_dict["NAME"], worker_id
        )

        try:
            with self.connection.cursor() as cursor:
                # Check if worker database already exists
                if self.database_exists(worker_db_name):
                    logger.warning(
                        f"Database {worker_db_name} already exists, dropping it"
                    )
                    self.drop_database(worker_db_name)

                # Create new database
                cursor.execute(f"CREATE DATABASE {worker_db_name}")

                # Get all tables from template database
                cursor.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = %s",
                    [self._template_db_name],
                )
                tables = [row[0] for row in cursor.fetchall()]

                # CREATE TABLE ... LIKE copies structure without rows
                for table in tables:
                    cursor.execute(
                        f"CREATE TABLE {worker_db_name}.{table} "
                        f"LIKE {self._template_db_name}.{table}"
                    )

                logger.info(f"Created MySQL database: {worker_db_name}")
                return worker_db_name

        except Exception as e:
            raise DatabaseCloneException(f"Failed to clone MySQL database: {e}") from e

    def clone_databases_batch(self, worker_ids: List[int]) -> List[str]:
        """
        Clone multiple MySQL databases in a single transaction for optimal performance.

        This method creates multiple worker databases in a single transaction,
        reducing overhead and improving performance for concurrent testing.

        Args:
            worker_ids (List[int]): List of worker IDs

        Returns:
            List[str]: List of created database names

        Raises:
            DatabaseCloneException: If batch cloning fails
        """
        # Ensure template database exists
        self._ensure_template_database()

        # Generate all database names
        db_names = [
            get_safe_worker_database_name(
                self.connection.settings_dict["NAME"], worker_id
            )
            for worker_id in worker_ids
        ]

        # MySQL commits DDL implicitly, so wrapping these in a transaction
        # protected nothing and the ROLLBACK was a no-op that left partially
        # created worker databases behind.  Track what was created and drop it
        # on failure to get the same all-or-nothing outcome.
        created: List[str] = []
        try:
            with self.connection.cursor() as cursor:
                for db_name in db_names:
                    # Check if database already exists
                    if self.database_exists(db_name):
                        logger.warning(
                            f"Database {db_name} already exists, dropping it"
                        )
                        self.drop_database(db_name)

                    # Create new database
                    cursor.execute(f"CREATE DATABASE {db_name}")
                    created.append(db_name)

                    # Get all tables from template database
                    cursor.execute(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = %s",
                        [self._template_db_name],
                    )
                    tables = [row[0] for row in cursor.fetchall()]

                    # CREATE TABLE ... LIKE copies structure without rows
                    for table in tables:
                        cursor.execute(
                            f"CREATE TABLE {db_name}.{table} "
                            f"LIKE {self._template_db_name}.{table}"
                        )

            logger.info(f"Created {len(db_names)} MySQL databases in batch")
            return db_names

        except Exception as e:
            for db_name in created:
                try:
                    self.drop_database(db_name)
                except Exception as cleanup_error:
                    logger.warning(
                        f"Failed to clean up {db_name} after batch failure: "
                        f"{cleanup_error}"
                    )
            raise DatabaseCloneException(
                f"Failed to clone MySQL databases in batch: {e}"
            ) from e

    def drop_database(self, db_name: str) -> None:
        """
        Drop MySQL database.

        Args:
            db_name (str): Database name to drop

        Raises:
            DatabaseCloneException: If dropping fails
        """
        # self.connection, not the global: during a concurrent run
        # connections['default'] is swapped per worker thread, so the global
        # can point at a different database than this cloner was built for.
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    f"DROP DATABASE IF EXISTS "
                    f"{assert_safe_identifier(db_name, 'database name')}"
                )
                logger.info(f"Dropped MySQL database: {db_name}")

        except Exception as e:
            raise DatabaseCloneException(
                f"Failed to drop MySQL database {db_name}: {e}"
            ) from e

    def database_exists(self, db_name: str) -> bool:
        """
        Check if MySQL database exists.

        Args:
            db_name (str): Database name to check

        Returns:
            bool: True if database exists
        """
        # self.connection, not the global: during a concurrent run
        # connections['default'] is swapped per worker thread, so the global
        # can point at a different database than this cloner was built for.
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM information_schema.schemata "
                    "WHERE schema_name = %s",
                    [db_name],
                )
                return cursor.fetchone() is not None
        except Exception:
            return False


def get_database_cloner(connection: Any) -> DatabaseCloner:
    """
    Get appropriate database cloner for connection.

    Args:
        connection: Django database connection

    Returns:
        DatabaseCloner: Appropriate cloner instance

    Raises:
        UnsupportedDatabase: If database backend is not supported
    """
    vendor = connection.vendor

    if vendor == "postgresql":
        return PostgreSQLCloner(connection)
    elif vendor == "mysql":
        return MySQLCloner(connection)
    elif vendor == "sqlite":
        return SQLiteCloner(connection)
    else:
        raise UnsupportedDatabase(
            f"Database backend '{vendor}' is not supported. "
            "Only PostgreSQL, MySQL, and SQLite are supported."
        )


def get_thread_safe_connection(alias: str = "default") -> Any:
    """
    Get a thread-safe database connection for worker operations.

    This function provides thread-safe access to database connections,
    ensuring that each worker thread has its own isolated connection
    to prevent race conditions and connection sharing issues.

    Args:
        alias (str): Database alias to connect to

    Returns:
        DatabaseWrapper: Thread-safe database connection

    Raises:
        DatabaseCloneException: If connection cannot be established
    """
    try:
        # Get connection from Django's connection manager
        db_connection = connections[alias]

        # Ensure connection is established
        db_connection.ensure_connection()

        return db_connection

    except Exception as e:
        raise DatabaseCloneException(
            f"Failed to establish thread-safe connection to '{alias}': {e}"
        ) from e


def get_worker_connection(
    worker_id: int, database_name: str, alias: str = "default"
) -> Any:
    """
    Get a dedicated database connection for a specific worker.

    Each worker gets its own Django database alias so that Django creates a
    completely independent DatabaseWrapper object (not a reference to the
    shared ``connections['default']`` object).  Sharing the same wrapper and
    mutating its ``settings_dict`` causes all "worker" connections to point at
    whatever database was configured last — the original connection-sharing bug.

    Args:
        worker_id (int): Worker ID
        database_name (str): Database name (or file path for SQLite) for the worker
        alias (str): Source database alias whose settings to copy

    Returns:
        DatabaseWrapper: Worker-specific database connection

    Raises:
        DatabaseCloneException: If connection cannot be established
    """

    worker_alias = f"{WORKER_ALIAS_PREFIX}{worker_id}"
    connection_key = f"{worker_id}_{database_name}_{alias}"

    with _connection_pool_lock:
        if connection_key in _connection_pool:
            cached = _connection_pool[connection_key]
            try:
                cached.cursor().execute("SELECT 1")
                return cached
            except Exception:
                del _connection_pool[connection_key]

        try:
            from django.conf import settings as django_settings

            # Build per-worker DB config derived from the source alias
            base_settings = connections[alias].settings_dict.copy()
            base_settings["NAME"] = database_name

            # Register a new Django alias — ConnectionHandler lazily creates
            # a fresh DatabaseWrapper when connections[worker_alias] is first
            # accessed, giving each worker a truly independent connection.
            django_settings.DATABASES[worker_alias] = base_settings

            worker_connection = connections[worker_alias]
            worker_connection.ensure_connection()

            _connection_pool[connection_key] = worker_connection
            logger.debug(f"Created worker connection {worker_alias} -> {database_name}")
            return worker_connection

        except Exception as e:
            raise DatabaseCloneException(
                f"Failed to create worker connection for worker {worker_id}: {e}"
            ) from e


def close_worker_connection(
    worker_id: int, database_name: str, alias: str = "default"
) -> None:
    """
    Close and remove a worker's database connection from the pool.

    Also removes the dynamic Django alias added by get_worker_connection.
    """

    worker_alias = f"{WORKER_ALIAS_PREFIX}{worker_id}"
    connection_key = f"{worker_id}_{database_name}_{alias}"

    with _connection_pool_lock:
        if connection_key in _connection_pool:
            try:
                _connection_pool[connection_key].close()
                logger.debug(f"Closed worker connection for worker {worker_id}")
            except Exception as e:
                logger.warning(
                    f"Error closing worker connection for worker {worker_id}: {e}"
                )
            finally:
                del _connection_pool[connection_key]

        # Remove the dynamic alias so Django doesn't keep a stale reference
        _unregister_worker_alias(worker_alias)


def clear_connection_pool() -> None:
    """
    Clear all connections from the connection pool.

    This function closes all cached connections and clears the pool,
    typically called during cleanup operations.
    """

    with _connection_pool_lock:
        for connection_key, db_connection in _connection_pool.items():
            try:
                db_connection.close()
                logger.debug(f"Closed connection: {connection_key}")
            except Exception as e:
                logger.warning(f"Error closing connection {connection_key}: {e}")

        _connection_pool.clear()

        # Also drop the dynamic worker aliases, exactly as
        # close_worker_connection does for a single worker.  Clearing only the
        # pool left them registered in settings.DATABASES, and Django's
        # test-database blocker then rejected every subsequent TestCase.
        from django.conf import settings as django_settings

        for worker_alias in [
            a
            for a in list(django_settings.DATABASES)
            if a.startswith(WORKER_ALIAS_PREFIX)
        ]:
            _unregister_worker_alias(worker_alias)

        logger.info("Connection pool cleared")


def get_connection_pool_stats() -> Dict[str, Any]:
    """
    Get statistics about the current connection pool.

    Returns:
        dict: Connection pool statistics
    """

    with _connection_pool_lock:
        return {
            "total_connections": len(_connection_pool),
            "connection_keys": list(_connection_pool.keys()),
            "pool_size": len(_connection_pool),
        }


@contextmanager
def worker_database(worker_id: int, connection: Any) -> Iterator[Tuple[str, Any]]:
    """
    Context manager for worker database operations with thread-safe connections.

    This context manager provides thread-safe database operations for workers,
    ensuring proper connection isolation and cleanup. It uses the connection
    pool to manage worker-specific connections efficiently.

    Args:
        worker_id (int): Worker ID
        connection: Django database connection

    Yields:
        tuple: (worker_database_name, worker_connection)

    Raises:
        DatabaseCloneException: If database operations fail
    """
    cloner = get_database_cloner(connection)
    worker_db_name = None
    worker_connection = None

    try:
        # Clone database for worker
        worker_db_name = cloner.clone_database(worker_id)

        # Get thread-safe connection for worker
        worker_connection = get_worker_connection(worker_id, worker_db_name)

        yield (worker_db_name, worker_connection)

    finally:
        # Clean up worker connection
        if worker_connection and worker_db_name:
            try:
                close_worker_connection(worker_id, worker_db_name)
            except Exception as e:
                logger.warning(
                    f"Failed to close worker connection for worker {worker_id}: {e}"
                )

        # Clean up worker database
        if worker_db_name and cloner.database_exists(worker_db_name):
            try:
                cloner.drop_database(worker_db_name)
            except Exception as e:
                logger.warning(f"Failed to drop worker database {worker_db_name}: {e}")


@contextmanager
def worker_database_with_isolation(
    worker_id: int, connection: Any
) -> Iterator[Tuple[str, Any]]:
    """
    Context manager for worker database operations with isolation verification.

    This context manager provides the same functionality as worker_database
    but also verifies database isolation to ensure no data leakage between
    workers. This is useful for debugging and ensuring test integrity.

    Args:
        worker_id (int): Worker ID
        connection: Django database connection

    Yields:
        tuple: (worker_database_name, worker_connection)

    Raises:
        DatabaseCloneException: If database operations fail or isolation is violated
    """
    with worker_database(worker_id, connection) as (worker_db_name, worker_connection):
        # Verify database is ready
        wait_for_database_ready(worker_db_name)

        # Create a simple isolation test
        try:
            with worker_connection.cursor() as cursor:
                # Create a test table unique to this worker
                cursor.execute(f"""
                    CREATE TABLE IF NOT EXISTS worker_{worker_id}_test (
                        id SERIAL PRIMARY KEY,
                        worker_id INTEGER DEFAULT {worker_id},
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

                # Insert a test record. The table name is an identifier and
                # so cannot be bound; worker_id is an int this package
                # generated, asserted here so that stays true. The statement
                # lives in a named variable so the nosec marker sits on the
                # line bandit reports and cannot be reflowed off it.
                if not isinstance(worker_id, int):
                    raise TypeError(f"worker_id must be an int, got {worker_id!r}")
                table = f"worker_{worker_id}_test"
                sql = f"INSERT INTO {table} (worker_id) VALUES (%s)"  # nosec B608
                cursor.execute(sql, [worker_id])

            yield (worker_db_name, worker_connection)

        finally:
            # Clean up test table
            try:
                with worker_connection.cursor() as cursor:
                    cursor.execute(f"DROP TABLE IF EXISTS worker_{worker_id}_test")
            except Exception as e:
                logger.warning(
                    f"Failed to cleanup test table for worker {worker_id}: {e}"
                )


def setup_test_databases(worker_count: int) -> List[str]:
    """
    Setup test databases for concurrent testing using batch operations.

    This function uses batch database creation for optimal performance,
    creating all worker databases in a single transaction when possible.
    It also implements template caching to reuse database templates
    across multiple test runs.

    Args:
        worker_count (int): Number of workers

    Returns:
        list: List of database names

    Raises:
        DatabaseCloneException: If setup fails
    """
    # Validate database permissions
    validate_database_permissions()

    cloner = get_database_cloner(connection)
    database_names = []

    try:
        # Use batch cloning if available for better performance
        if hasattr(cloner, "clone_databases_batch"):
            worker_ids = list(range(worker_count))
            database_names = cloner.clone_databases_batch(worker_ids)
            logger.info(
                f"Created {len(database_names)} databases using batch operation"
            )
        else:
            # Fallback to individual cloning
            for worker_id in range(worker_count):
                db_name = cloner.clone_database(worker_id)
                database_names.append(db_name)
            logger.info(
                f"Created {len(database_names)} databases using individual cloning"
            )

        return database_names

    except Exception as e:
        # Clean up any created databases
        for created_db in database_names:
            try:
                cloner.drop_database(created_db)
            except Exception as cleanup_error:
                logger.warning(
                    f"Failed to cleanup database {created_db}: {cleanup_error}"
                )

        raise DatabaseCloneException(f"Failed to setup test databases: {e}") from e


def setup_test_databases_with_connections(
    worker_count: int,
) -> Dict[int, Tuple[str, Any]]:
    """
    Setup test databases and create worker connections.

    This function sets up test databases and creates dedicated
    connections for each worker, ensuring proper isolation and
    thread safety.

    Args:
        worker_count (int): Number of workers

    Returns:
        dict: Mapping of worker_id to (database_name, connection)

    Raises:
        DatabaseCloneException: If setup fails
    """
    # Setup databases
    database_names = setup_test_databases(worker_count)

    # Create worker connections
    worker_connections = {}

    try:
        for worker_id, database_name in enumerate(database_names):
            worker_connection = get_worker_connection(worker_id, database_name)
            worker_connections[worker_id] = (database_name, worker_connection)

        logger.info(f"Created {len(worker_connections)} worker connections")
        return worker_connections

    except Exception as e:
        # Cleanup on error
        for worker_id, (database_name, conn) in worker_connections.items():
            try:
                close_worker_connection(worker_id, database_name)
            except Exception as cleanup_error:
                # Best-effort cleanup on a path that is already failing: the
                # original exception is the one worth raising. Logged rather
                # than swallowed, because a connection that will not close is
                # exactly what someone debugging a hung run needs to see.
                logger.debug(
                    f"Could not close worker {worker_id} connection to "
                    f"{database_name} during cleanup: {cleanup_error}"
                )

        # Also cleanup databases
        cloner = get_database_cloner(connection)
        for database_name in database_names:
            try:
                cloner.drop_database(database_name)
            except Exception as cleanup_error:
                # As above: a leftover database is worth a line in the log,
                # since the next run will collide with it.
                logger.debug(
                    f"Could not drop {database_name} during cleanup: "
                    f"{cleanup_error}"
                )

        raise DatabaseCloneException(
            f"Failed to setup test databases with connections: {e}"
        ) from e


def teardown_test_databases(database_names: List[str]) -> None:
    """
    Teardown test databases with connection cleanup.

    This function drops test databases and cleans up any associated
    connections from the connection pool to prevent resource leaks.

    Args:
        database_names (list): List of database names to drop

    Raises:
        DatabaseCloneException: If teardown fails
    """
    cloner = get_database_cloner(connection)

    # Close any worker connections to these databases
    pool_stats = get_connection_pool_stats()
    for connection_key in pool_stats["connection_keys"]:
        # Parse connection key to get worker_id and database_name
        parts = connection_key.split("_")
        if len(parts) >= 3:
            worker_id = int(parts[0])
            database_name = "_".join(
                parts[1:-1]
            )  # Everything except first and last parts
            if database_name in database_names:
                close_worker_connection(worker_id, database_name)

    # Drop databases
    for db_name in database_names:
        try:
            if cloner.database_exists(db_name):
                cloner.drop_database(db_name)
                logger.debug(f"Dropped test database: {db_name}")
        except Exception as e:
            logger.warning(f"Failed to drop test database {db_name}: {e}")


def teardown_test_databases_with_connections(
    worker_connections: Dict[int, Tuple[str, Any]],
) -> None:
    """
    Teardown test databases and close worker connections.

    This function properly cleans up both databases and their associated
    connections, ensuring complete resource cleanup.

    Args:
        worker_connections (dict): Mapping of worker_id to (database_name, connection)

    Raises:
        DatabaseCloneException: If teardown fails
    """
    # Close all worker connections
    for worker_id, (database_name, conn) in worker_connections.items():
        try:
            close_worker_connection(worker_id, database_name)
        except Exception as e:
            logger.warning(
                f"Failed to close worker connection for worker {worker_id}: {e}"
            )

    # Drop databases
    database_names = [db_name for _, (db_name, _) in worker_connections.items()]
    teardown_test_databases(database_names)


def wait_for_database_ready(db_name: str, timeout: int = 30) -> bool:
    """
    Wait for database to be ready with thread-safe connection.

    This function uses thread-safe connections to test database readiness,
    ensuring proper isolation and preventing connection conflicts.

    Args:
        db_name (str): Database name
        timeout (int): Timeout in seconds

    Returns:
        bool: True if database is ready

    Raises:
        DatabaseCloneException: If database is not ready within timeout
    """
    cloner = get_database_cloner(connection)
    start_time = time.time()

    while time.time() - start_time < timeout:
        if cloner.database_exists(db_name):
            try:
                # Use thread-safe connection to test database
                test_connection = get_thread_safe_connection()
                test_connection.settings_dict = test_connection.settings_dict.copy()
                test_connection.settings_dict["NAME"] = db_name

                # Test connection to the database
                with test_connection.cursor() as cursor:
                    cursor.execute("SELECT 1")

                # Close test connection
                test_connection.close()
                return True

            except Exception as probe_error:
                # Each candidate is tried in turn; a failure here means this
                # one is not usable, not that the operation failed.
                logger.debug(f"Isolation probe attempt failed: {probe_error}")

        time.sleep(0.1)

    raise DatabaseCloneException(
        f"Database {db_name} not ready within {timeout} seconds"
    )


def terminate_connections(db_name: str, vendor: str) -> None:
    """
    Terminate all connections to a database.

    Args:
        db_name (str): Database name
        vendor (str): Database vendor ('postgresql', 'mysql', etc.)
    """
    try:
        with connection.cursor() as cursor:
            if vendor == "postgresql":
                # PostgreSQL implementation
                cursor.execute(
                    """
                    SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = %s
                    AND pid <> pg_backend_pid()
                    """,
                    [db_name],
                )
            elif vendor == "mysql":
                # MySQL implementation
                cursor.execute(
                    """
                    SELECT CONCAT('KILL ', id, ';')
                    FROM information_schema.processlist
                    WHERE db = %s
                    AND id <> CONNECTION_ID()
                    """,
                    [db_name],
                )
                results = cursor.fetchall()
                for result in results:
                    if result[0]:
                        cursor.execute(result[0])
            elif vendor in ("sqlite", "sqlite3"):
                # No-op for SQLite - file-based database doesn't need connection
                # termination.  Django reports this vendor as 'sqlite'; matching
                # only 'sqlite3' sent it to the unsupported-vendor warning below.
                logger.debug(f"SQLite: Skipping connection termination for {db_name}")
            # Add other database support as needed
            else:
                logger.warning(
                    f"Terminate connections not implemented for vendor: {vendor}"
                )

    except Exception as e:
        logger.warning(f"Failed to terminate connections for {db_name}: {e}")


def verify_database_isolation(
    worker_connections: Dict[int, Tuple[str, Any]],
) -> bool:
    """
    Verify that worker databases are properly isolated.

    This function tests that each worker database is isolated from others
    by creating test data in one database and verifying it doesn't appear
    in other databases.

    Args:
        worker_connections (dict): Mapping of worker_id to (database_name, connection)

    Returns:
        bool: True if all databases are properly isolated

    Raises:
        DatabaseCloneException: If isolation verification fails
    """
    if len(worker_connections) < 2:
        return True

    first_worker_id = min(worker_connections.keys())
    first_db_name, first_connection = worker_connections[first_worker_id]

    # Use portable DDL: INTEGER PRIMARY KEY works on SQLite, PostgreSQL, and MySQL.
    try:
        with first_connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS dct_isolation_test "
                "(id INTEGER PRIMARY KEY, worker_id INTEGER, test_data TEXT)"
            )
            cursor.execute(
                "INSERT INTO dct_isolation_test (worker_id, test_data) VALUES (%s, %s)",
                [first_worker_id, f"from_worker_{first_worker_id}"],
            )

        for worker_id, (db_name, conn) in worker_connections.items():
            if worker_id == first_worker_id:
                continue
            with conn.cursor() as cursor:
                try:
                    cursor.execute("SELECT COUNT(*) FROM dct_isolation_test")
                    count = cursor.fetchone()[0]
                except Exception:
                    # Table doesn't exist in this DB → correctly isolated
                    count = 0

                if count > 0:
                    raise DatabaseCloneException(
                        f"Database isolation failed: Worker {worker_id} database "
                        f"contains data from worker {first_worker_id}"
                    )

        logger.info("Database isolation verification passed")
        return True

    except DatabaseCloneException:
        raise
    except Exception as e:
        raise DatabaseCloneException(
            f"Database isolation verification failed: {e}"
        ) from e
    finally:
        try:
            with first_connection.cursor() as cursor:
                cursor.execute("DROP TABLE IF EXISTS dct_isolation_test")
        except Exception as cleanup_error:
            # In a finally block, so raising here would mask whatever the
            # body was already raising.
            logger.debug(f"Could not drop the isolation probe table: {cleanup_error}")
