import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, mock_open, MagicMock
from datetime import datetime
from store_manager import BackupInProgressError, StoreManager
from xtrabackup import XtraBackup


class TestBackupRecovery(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_interrupted_backup_and_lock(self):
        with StoreManager.open(self.root) as store:
            path = Path(store.current_dir.path)
            (path / 'backup.tar.gz').write_bytes(b'partial')
            with self.assertRaises(BackupInProgressError):
                with StoreManager.open(self.root):
                    self.fail('Concurrent backup acquired the lock')
            self.assertTrue((path / 'backup.tar.gz').exists())

        with patch('shutil.disk_usage', side_effect=[MagicMock(free=n) for n in (10, 110, 110)]):
            with StoreManager.open(self.root) as retry:
                self.assertEqual(retry.recovered, [(str(path), 100)])
                self.assertEqual(retry.current_dir.bytes_free, 110)
                self.assertEqual(retry.previous_dir.path, '')
                self.assertFalse((path / 'backup.tar.gz').exists())

    def test_recovery_protects_existing_backups_and_links(self):
        legacy = self.root / 'opa_20250101-010000'
        completed = self.root / 'opa_20250102-010000'
        other = self.root / 'opa_other'
        for path in (legacy, completed, other):
            path.mkdir()
        (completed / 'info.json').write_text('{}')
        (completed / '.incomplete').touch()
        (other / '.incomplete').touch()
        (self.root / 'opa_20250103-010000').symlink_to(other)
        (legacy / '.incomplete').symlink_to(other / '.incomplete')
        with StoreManager.open(self.root) as store:
            self.assertEqual(store.recovered, [])
            self.assertEqual(store.previous_dir.path, str(completed))
            self.assertTrue(legacy.exists())
            self.assertTrue(other.exists())

    @patch('xtrabackup.MySQLInfo')
    def test_only_successful_compression_completes_backup(self, mysql):
        mysql.return_value.data_dir.bytes_used = 100
        mysql.return_value.get_databases_size.return_value = 100
        config = MagicMock(streamcompress=False, prepare=False, tgz=True)
        with StoreManager.open(self.root) as store:
            marker = Path(store.current_dir.path) / '.incomplete'
            backup = XtraBackup(config, store, MagicMock())
            backup._execute_regular = MagicMock(return_value=True)
            backup._compress_to_tgz = MagicMock(side_effect=[False, True])
            self.assertEqual(backup.execute().failed, 1)
            self.assertTrue(marker.exists())
            self.assertEqual(backup.execute().successful, 1)
            self.assertFalse(marker.exists())
            self.assertTrue((self.root / 'last' / 'info.json').exists())

    def test_cleanup_before_reserves_one_slot(self):
        previous = self.root / 'opa_20250101-010000'
        previous.mkdir()
        with StoreManager.open(self.root) as store:
            self.assertEqual(store.cleanup_before(2), [])
            self.assertTrue(previous.exists())
            self.assertTrue(Path(store.current_dir.path).exists())


class TestStoreManager(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        session = StoreManager.open(temp.name)
        self.store_manager = session.__enter__()
        self.addCleanup(session.__exit__, None, None, None)

        # Mocking an object for previous_dir
        self.store_manager.previous_dir = type('', (), {})()
        self.store_manager.previous_dir.path = '/mock/path'

    @patch('builtins.open', new_callable=mock_open, read_data='2023-10-01T12:00:00')
    @patch('os.path.join', return_value='/mock/path/database.timestamp')
    def test_get_previous_database_backup_time(self, mock_join, mock_open):
        # Test the method with a mocked timestamp file
        database = 'database'
        expected_time = datetime.fromisoformat('2023-10-01T12:00:00')

        result = self.store_manager.get_previous_database_backup_time(database)

        self.assertEqual(result, expected_time)
        mock_join.assert_called_once_with('/mock/path', 'database.timestamp')
        mock_open.assert_called_once_with('/mock/path/database.timestamp', 'r')

    @patch('os.path.join', return_value='/mock/path/database.timestamp')
    def test_get_previous_database_backup_time_file_not_found(self, mock_join):
        # Test the method when the timestamp file does not exist
        database = 'database'
        expected_time = datetime(1900, 1, 1, 0, 0, 0)

        with patch('builtins.open', side_effect=FileNotFoundError):
            result = self.store_manager.get_previous_database_backup_time(database)

        self.assertEqual(result, expected_time)
        mock_join.assert_called_once_with('/mock/path', 'database.timestamp')

    @patch('store_manager.shutil.rmtree')
    @patch('store_manager.os.rename')
    def test_remove_skipped(self, mock_rename, mock_rmtree):
        """Test the remove_skipped method - happy path"""
        # Set up current_dir mock
        self.store_manager.current_dir = MagicMock()
        self.store_manager.current_dir.path = '/tmp/opa_20231001-120000'
        self.store_manager.backup_dir = '/tmp'

        # Call the method
        self.store_manager.remove_skipped()

        # Verify os.rename was called to move the log file
        mock_rename.assert_called_once_with(
            '/tmp/opa_20231001-120000/opa.log',
            '/tmp/last.log'
        )

        # Verify shutil.rmtree was called to remove the directory
        mock_rmtree.assert_called_once_with('/tmp/opa_20231001-120000')

    @patch('store_manager.shutil.rmtree')
    @patch('store_manager.os.rename')
    def test_remove_skipped_with_different_paths(self, mock_rename, mock_rmtree):
        """Test remove_skipped with different directory paths"""
        # Set up with different paths
        self.store_manager.current_dir = MagicMock()
        self.store_manager.current_dir.path = '/var/backups/mysql/opa_20231002-180000'
        self.store_manager.backup_dir = '/var/backups/mysql'

        # Call the method
        self.store_manager.remove_skipped()

        # Verify correct paths are used
        mock_rename.assert_called_once_with(
            '/var/backups/mysql/opa_20231002-180000/opa.log',
            '/var/backups/mysql/last.log'
        )
        mock_rmtree.assert_called_once_with('/var/backups/mysql/opa_20231002-180000')

    @patch('shutil.rmtree')
    @patch('os.rename', side_effect=FileNotFoundError('Log file not found'))
    def test_remove_skipped_no_log_file(self, mock_rename, mock_rmtree):
        """Test remove_skipped when log file doesn't exist"""
        # Set up current_dir mock
        self.store_manager.current_dir = MagicMock()
        self.store_manager.current_dir.path = '/tmp/opa_20231001-120000'
        self.store_manager.backup_dir = '/tmp'

        # The method should raise the exception since it doesn't handle FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            self.store_manager.remove_skipped()

        # Verify rename was attempted
        mock_rename.assert_called_once()

        # Verify rmtree was not called since rename failed
        mock_rmtree.assert_not_called()


if __name__ == '__main__':
    unittest.main()
