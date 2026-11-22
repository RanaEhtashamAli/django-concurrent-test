"""
Database tests for django-concurrent-test package.
"""

import unittest
from unittest.mock import patch, MagicMock, call
from django.conf import settings
from django.test import TestCase, override_settings

from django_concurrent_test.exceptions import (
    DatabaseCloneException,
    UnsupportedDatabase,
    PermissionException,
)
from django_concurrent_test.db import (
    clear_connection_pool,
    DatabaseCloner,
    PostgreSQLCloner,
    MySQLCloner,
    SQLiteCloner,
    get_database_cloner,
    worker_database,
    setup_test_databases,
    teardown_test_databases,
    wait_for_database_ready,
)


class DatabaseClonerBaseTests(TestCase):
    """Test base DatabaseCloner class."""
    
    def test_database_cloner_abstract_methods(self):
        """Test that DatabaseCloner is abstract."""
        cloner = DatabaseCloner(MagicMock())
        
        with self.assertRaises(NotImplementedError):
            cloner.clone_database(1)
        
        with self.assertRaises(NotImplementedError):
            cloner.drop_database('test_db')
        
        with self.assertRaises(NotImplementedError):
            cloner.database_exists('test_db')


class PostgreSQLClonerTests(TestCase):
    """Test PostgreSQL database cloning."""
    
    def setUp(self):
        """Set up test environment."""
        self.mock_connection = MagicMock()
        self.mock_connection.vendor = 'postgresql'
        self.mock_connection.settings_dict = {
            'NAME': 'test_main',
            'USER': 'test_user',
        }
        self.cloner = PostgreSQLCloner(self.mock_connection)
    
    @patch('django_concurrent_test.db.get_safe_worker_database_name')
    def test_clone_database_success(self, mock_get_name):
        """Test successful PostgreSQL database cloning."""
        mock_get_name.return_value = 'test_main_worker_1'
        
        mock_cursor = MagicMock()
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor

        # Mock database exists check
        self.cloner.database_exists = MagicMock(return_value=False)
        self.cloner._ensure_template_database = MagicMock()
        self.cloner._template_db_name = 'test_main_template'

        result = self.cloner.clone_database(1)

        self.assertEqual(result, 'test_main_worker_1')
        # Cloned directly from the template database: Postgres copies the
        # schema itself, no helper function involved.
        mock_cursor.execute.assert_called_with(
            "CREATE DATABASE test_main_worker_1 "
            "TEMPLATE test_main_template"
        )
    
    @patch('django_concurrent_test.db.get_safe_worker_database_name')
    def test_clone_database_exists(self, mock_get_name):
        """Test PostgreSQL database cloning when database already exists."""
        mock_get_name.return_value = 'test_main_worker_1'
        
        mock_cursor = MagicMock()
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        # Mock database exists check
        self.cloner.database_exists = MagicMock(return_value=True)
        self.cloner.drop_database = MagicMock()
        
        result = self.cloner.clone_database(1)
        
        self.assertEqual(result, 'test_main_worker_1')
        self.cloner.drop_database.assert_called_with('test_main_worker_1')
    
    @patch('django_concurrent_test.db.get_safe_worker_database_name')
    def test_clone_database_failure(self, mock_get_name):
        """Test PostgreSQL database cloning failure."""
        mock_get_name.return_value = 'test_main_worker_1'
        
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = Exception("Database error")
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor

        self.cloner.database_exists = MagicMock(return_value=False)
        # Template setup is a separate step with its own error message; stub it
        # so this asserts on the clone failure itself.
        self.cloner._ensure_template_database = MagicMock()
        self.cloner._template_db_name = 'test_main_template'

        with self.assertRaises(DatabaseCloneException) as cm:
            self.cloner.clone_database(1)

        self.assertIn("Failed to clone PostgreSQL database", str(cm.exception))
    
    def test_drop_database_success(self):
        """Test successful PostgreSQL database dropping."""
        mock_cursor = MagicMock()
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        self.cloner.drop_database('test_db')
        
        # Check that terminate and drop commands were executed
        calls = mock_cursor.execute.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIn("pg_terminate_backend", str(calls[0]))
        self.assertIn("DROP DATABASE IF EXISTS test_db", str(calls[1]))
    
    def test_drop_database_failure(self):
        """Test PostgreSQL database dropping failure."""
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = Exception("Drop error")
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        with self.assertRaises(DatabaseCloneException) as cm:
            self.cloner.drop_database('test_db')
        
        self.assertIn("Failed to drop PostgreSQL database", str(cm.exception))
    
    def test_database_exists_true(self):
        """Test PostgreSQL database existence check - exists."""
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = [1]
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        result = self.cloner.database_exists('test_db')
        
        self.assertTrue(result)
        mock_cursor.execute.assert_called_with(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            ['test_db']
        )
    
    def test_database_exists_false(self):
        """Test PostgreSQL database existence check - doesn't exist."""
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        result = self.cloner.database_exists('test_db')
        
        self.assertFalse(result)
    
    def test_database_exists_exception(self):
        """Test PostgreSQL database existence check with exception."""
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = Exception("Query error")
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        result = self.cloner.database_exists('test_db')
        
        self.assertFalse(result)


class MySQLClonerTests(TestCase):
    """Test MySQL database cloning."""
    
    def setUp(self):
        """Set up test environment."""
        self.mock_connection = MagicMock()
        self.mock_connection.vendor = 'mysql'
        self.mock_connection.settings_dict = {
            'NAME': 'test_main',
        }
        self.cloner = MySQLCloner(self.mock_connection)
    
    @patch('django_concurrent_test.db.get_safe_worker_database_name')
    def test_clone_database_success(self, mock_get_name):
        """Test successful MySQL database cloning."""
        mock_get_name.return_value = 'test_main_worker_1'
        
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [['table1'], ['table2']]
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor

        # Mock database exists check
        self.cloner.database_exists = MagicMock(return_value=False)
        # Template setup issues its own queries; stub it so the assertions
        # below describe the clone itself.
        self.cloner._ensure_template_database = MagicMock()
        self.cloner._template_db_name = 'test_main_template'

        result = self.cloner.clone_database(1)

        self.assertEqual(result, 'test_main_worker_1')

        # Check that create database and table commands were executed
        executed = [str(c) for c in mock_cursor.execute.call_args_list]
        self.assertIn("CREATE DATABASE test_main_worker_1", executed[0])
        self.assertTrue(
            any("CREATE TABLE test_main_worker_1.table1" in c for c in executed),
            executed,
        )
        self.assertTrue(
            any("CREATE TABLE test_main_worker_1.table2" in c for c in executed),
            executed,
        )
    
    @patch('django_concurrent_test.db.get_safe_worker_database_name')
    def test_clone_database_exists(self, mock_get_name):
        """Test MySQL database cloning when database already exists."""
        mock_get_name.return_value = 'test_main_worker_1'
        
        mock_cursor = MagicMock()
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        # Mock database exists check
        self.cloner.database_exists = MagicMock(return_value=True)
        self.cloner.drop_database = MagicMock()
        
        result = self.cloner.clone_database(1)
        
        self.assertEqual(result, 'test_main_worker_1')
        self.cloner.drop_database.assert_called_with('test_main_worker_1')
    
    @patch('django_concurrent_test.db.get_safe_worker_database_name')
    def test_clone_database_failure(self, mock_get_name):
        """Test MySQL database cloning failure."""
        mock_get_name.return_value = 'test_main_worker_1'
        
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = Exception("Database error")
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        self.cloner.database_exists = MagicMock(return_value=False)
        
        with self.assertRaises(DatabaseCloneException) as cm:
            self.cloner.clone_database(1)
        
        self.assertIn("Failed to clone MySQL database", str(cm.exception))
    
    def test_drop_database_success(self):
        """Test successful MySQL database dropping."""
        mock_cursor = MagicMock()
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        self.cloner.drop_database('test_db')
        
        mock_cursor.execute.assert_called_with("DROP DATABASE IF EXISTS test_db")
    
    def test_drop_database_failure(self):
        """Test MySQL database dropping failure."""
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = Exception("Drop error")
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        with self.assertRaises(DatabaseCloneException) as cm:
            self.cloner.drop_database('test_db')
        
        self.assertIn("Failed to drop MySQL database", str(cm.exception))
    
    def test_database_exists_true(self):
        """Test MySQL database existence check - exists."""
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = [1]
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        result = self.cloner.database_exists('test_db')
        
        self.assertTrue(result)
        mock_cursor.execute.assert_called_with(
            "SELECT 1 FROM information_schema.schemata WHERE schema_name = %s",
            ['test_db']
        )
    
    def test_database_exists_false(self):
        """Test MySQL database existence check - doesn't exist."""
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        result = self.cloner.database_exists('test_db')
        
        self.assertFalse(result)
    
    def test_database_exists_exception(self):
        """Test MySQL database existence check with exception."""
        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = Exception("Query error")
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        
        result = self.cloner.database_exists('test_db')
        
        self.assertFalse(result)


class MySQLSyntaxTests(TestCase):
    """MySQL clone statements must be syntax MySQL actually accepts."""

    def setUp(self):
        self.mock_connection = MagicMock()
        self.mock_connection.vendor = 'mysql'
        self.mock_connection.settings_dict = {'NAME': 'test_main'}
        self.cloner = MySQLCloner(self.mock_connection)
        self.cloner._ensure_template_database = MagicMock()
        self.cloner._template_db_name = 'test_main_template'
        self.cloner.database_exists = MagicMock(return_value=False)

    @patch('django_concurrent_test.db.get_safe_worker_database_name')
    def test_clone_uses_plain_create_table_like(self, mock_get_name):
        """CREATE TABLE ... LIKE copies structure; IGNORE DATA is not MySQL."""
        mock_get_name.return_value = 'test_main_worker_1'
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [['table1']]
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor

        self.cloner.clone_database(1)

        executed = [str(c) for c in mock_cursor.execute.call_args_list]
        self.assertFalse(
            any('IGNORE DATA' in statement for statement in executed), executed
        )
        mock_cursor.execute.assert_any_call(
            "CREATE TABLE test_main_worker_1.table1 "
            "LIKE test_main_template.table1"
        )

    def test_batch_does_not_wrap_create_database_in_a_transaction(self):
        """MySQL commits DDL implicitly, so the rollback protected nothing."""
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [['table1']]
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor

        self.cloner.clone_databases_batch([0, 1])

        executed = [str(c) for c in mock_cursor.execute.call_args_list]
        self.assertNotIn("call('START TRANSACTION')", executed)
        self.assertNotIn("call('COMMIT')", executed)
        self.assertFalse(
            any('IGNORE DATA' in statement for statement in executed), executed
        )

    def test_batch_drops_what_it_created_when_one_fails(self):
        """A partial batch must not leak worker databases."""
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [['table1']]
        self.mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        self.cloner.drop_database = MagicMock()

        # Succeed for worker 0, then fail partway through worker 1.
        calls = {'n': 0}

        def execute(statement, *args):
            if statement.startswith('CREATE DATABASE'):
                calls['n'] += 1
                if calls['n'] == 2:
                    raise Exception("disk full")

        mock_cursor.execute.side_effect = execute

        with self.assertRaises(DatabaseCloneException):
            self.cloner.clone_databases_batch([0, 1])

        self.cloner.drop_database.assert_called_once_with('test_main_worker_0')


class DatabaseClonerFactoryTests(TestCase):
    """Test database cloner factory function."""
    
    def test_get_database_cloner_postgresql(self):
        """Test getting PostgreSQL cloner."""
        mock_connection = MagicMock()
        mock_connection.vendor = 'postgresql'
        
        cloner = get_database_cloner(mock_connection)
        
        self.assertIsInstance(cloner, PostgreSQLCloner)
        self.assertEqual(cloner.vendor, 'postgresql')
    
    def test_get_database_cloner_mysql(self):
        """Test getting MySQL cloner."""
        mock_connection = MagicMock()
        mock_connection.vendor = 'mysql'
        
        cloner = get_database_cloner(mock_connection)
        
        self.assertIsInstance(cloner, MySQLCloner)
        self.assertEqual(cloner.vendor, 'mysql')
    
    def test_get_database_cloner_sqlite(self):
        """Test getting SQLite cloner."""
        mock_connection = MagicMock()
        mock_connection.vendor = 'sqlite'

        cloner = get_database_cloner(mock_connection)

        self.assertIsInstance(cloner, SQLiteCloner)
        self.assertEqual(cloner.vendor, 'sqlite')

    def test_get_database_cloner_unsupported(self):
        """Test getting cloner for unsupported database."""
        mock_connection = MagicMock()
        mock_connection.vendor = 'oracle'

        with self.assertRaises(UnsupportedDatabase) as cm:
            get_database_cloner(mock_connection)

        self.assertIn("not supported", str(cm.exception))


class WorkerDatabaseContextTests(TestCase):
    """Test worker database context manager."""

    def setUp(self):
        """Swap out the connection registry.

        worker_database registers a Django alias per worker via
        get_worker_connection.  Doing that for real inside a TestCase leaves
        the alias in settings.DATABASES while Django's test-database blocker
        is installed, which then fails unrelated tests.
        """
        clear_connection_pool()
        self.addCleanup(clear_connection_pool)

        default = MagicMock()
        default.settings_dict = {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': 'base_db',
        }
        worker = MagicMock()
        worker.alias = 'dct_worker_1'
        registry = {'default': default, 'dct_worker_1': worker}

        patcher = patch('django_concurrent_test.db.connections', registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        settings_patcher = patch.dict(settings.DATABASES, {}, clear=False)
        settings_patcher.start()
        self.addCleanup(settings_patcher.stop)
    
    @patch('django_concurrent_test.db.get_database_cloner')
    def test_worker_database_success(self, mock_get_cloner):
        """Test successful worker database context."""
        mock_cloner = MagicMock()
        mock_cloner.clone_database.return_value = 'test_worker_1'
        mock_cloner.database_exists.return_value = True
        mock_get_cloner.return_value = mock_cloner
        
        mock_connection = MagicMock()
        
        with worker_database(1, mock_connection) as (db_name, worker_conn):
            self.assertEqual(db_name, 'test_worker_1')
            self.assertIsNotNone(worker_conn)
        
        # Check that database was cloned and dropped
        mock_cloner.clone_database.assert_called_with(1)
        mock_cloner.drop_database.assert_called_with('test_worker_1')
    
    @patch('django_concurrent_test.db.get_database_cloner')
    def test_worker_database_clone_failure(self, mock_get_cloner):
        """Test worker database context with clone failure."""
        mock_cloner = MagicMock()
        mock_cloner.clone_database.side_effect = DatabaseCloneException("Clone failed")
        mock_get_cloner.return_value = mock_cloner
        
        mock_connection = MagicMock()
        
        with self.assertRaises(DatabaseCloneException):
            with worker_database(1, mock_connection):
                pass
        
        # Check that drop was not called
        mock_cloner.drop_database.assert_not_called()
    
    @patch('django_concurrent_test.db.get_database_cloner')
    def test_worker_database_drop_failure(self, mock_get_cloner):
        """Test worker database context with drop failure."""
        mock_cloner = MagicMock()
        mock_cloner.clone_database.return_value = 'test_worker_1'
        mock_cloner.database_exists.return_value = True
        mock_cloner.drop_database.side_effect = Exception("Drop failed")
        mock_get_cloner.return_value = mock_cloner
        
        mock_connection = MagicMock()
        
        # Should not raise exception, just log warning
        with worker_database(1, mock_connection) as (db_name, _worker_conn):
            self.assertEqual(db_name, 'test_worker_1')


class DatabaseSetupTeardownTests(TestCase):
    """Test database setup and teardown functions."""
    
    # These patch the cloner the functions build, not the functions
    # themselves: patching the function under test only rebinds the module
    # attribute, leaving the imported name — and so the assertions — inert.

    @patch('django_concurrent_test.db.get_database_cloner')
    @patch('django_concurrent_test.db.validate_database_permissions')
    def test_setup_test_databases_success(self, mock_validate, mock_get_cloner):
        """Test successful test database setup."""
        mock_cloner = MagicMock()
        mock_cloner.clone_databases_batch.return_value = ['test_worker_0', 'test_worker_1']
        mock_get_cloner.return_value = mock_cloner

        result = setup_test_databases(2)

        self.assertEqual(result, ['test_worker_0', 'test_worker_1'])
        mock_validate.assert_called_once()
        mock_cloner.clone_databases_batch.assert_called_with([0, 1])

    @patch('django_concurrent_test.db.get_database_cloner')
    @patch('django_concurrent_test.db.validate_database_permissions')
    def test_setup_test_databases_failure(self, mock_validate, mock_get_cloner):
        """Test test database setup failure."""
        mock_cloner = MagicMock()
        mock_cloner.clone_databases_batch.side_effect = Exception("Setup failed")
        mock_get_cloner.return_value = mock_cloner

        with self.assertRaises(DatabaseCloneException) as cm:
            setup_test_databases(2)

        self.assertIn("Failed to setup test databases", str(cm.exception))

    @patch('django_concurrent_test.db.get_connection_pool_stats')
    @patch('django_concurrent_test.db.get_database_cloner')
    def test_teardown_test_databases_success(self, mock_get_cloner, mock_pool_stats):
        """Test successful test database teardown."""
        mock_pool_stats.return_value = {'connection_keys': []}
        mock_cloner = MagicMock()
        mock_cloner.database_exists.return_value = True
        mock_get_cloner.return_value = mock_cloner

        teardown_test_databases(['test_worker_0', 'test_worker_1'])

        mock_cloner.drop_database.assert_has_calls(
            [call('test_worker_0'), call('test_worker_1')]
        )

    @patch('django_concurrent_test.db.get_connection_pool_stats')
    @patch('django_concurrent_test.db.get_database_cloner')
    def test_teardown_test_databases_failure(self, mock_get_cloner, mock_pool_stats):
        """Test test database teardown with failure."""
        mock_pool_stats.return_value = {'connection_keys': []}
        mock_cloner = MagicMock()
        mock_cloner.database_exists.return_value = True
        mock_cloner.drop_database.side_effect = Exception("Teardown failed")
        mock_get_cloner.return_value = mock_cloner

        # Should not raise exception, just log warning
        teardown_test_databases(['test_worker_0'])


class DatabaseReadyTests(TestCase):
    """Test database ready checking."""
    
    @patch('django_concurrent_test.db.get_thread_safe_connection')
    @patch('django_concurrent_test.db.get_database_cloner')
    def test_wait_for_database_ready_success(self, mock_get_cloner, mock_get_conn):
        """Test successful database ready check."""
        mock_cloner = MagicMock()
        mock_cloner.database_exists.return_value = True
        mock_get_cloner.return_value = mock_cloner

        mock_connection = MagicMock()
        mock_connection.settings_dict = {'NAME': 'placeholder'}
        mock_cursor = MagicMock()
        mock_connection.cursor.return_value.__enter__.return_value = mock_cursor
        # The probe connection comes from get_thread_safe_connection; without
        # patching it this test opened a real one and the mock went unused.
        mock_get_conn.return_value = mock_connection

        result = wait_for_database_ready('test_db', timeout=1)

        self.assertTrue(result)
        mock_cloner.database_exists.assert_called_with('test_db')
        mock_cursor.execute.assert_called_with("SELECT 1")
    
    @patch('django_concurrent_test.db.get_database_cloner')
    def test_wait_for_database_ready_timeout(self, mock_get_cloner):
        """Test database ready check timeout."""
        mock_cloner = MagicMock()
        mock_cloner.database_exists.return_value = False
        mock_get_cloner.return_value = mock_cloner
        
        mock_connection = MagicMock()
        
        with self.assertRaises(DatabaseCloneException) as cm:
            wait_for_database_ready('test_db', timeout=0.1)
        
        self.assertIn("not ready within", str(cm.exception))
    
    @patch('django_concurrent_test.db.get_thread_safe_connection')
    @patch('django_concurrent_test.db.get_database_cloner')
    def test_wait_for_database_ready_connection_failure(self, mock_get_cloner, mock_get_conn):
        """Test database ready check with connection failure."""
        mock_cloner = MagicMock()
        mock_cloner.database_exists.return_value = True
        mock_get_cloner.return_value = mock_cloner

        mock_connection = MagicMock()
        mock_connection.settings_dict = {'NAME': 'placeholder'}
        mock_connection.cursor.side_effect = Exception("Connection failed")
        mock_get_conn.return_value = mock_connection

        with self.assertRaises(DatabaseCloneException) as cm:
            wait_for_database_ready('test_db', timeout=0.1)

        self.assertIn("not ready within", str(cm.exception))


if __name__ == '__main__':
    unittest.main() 