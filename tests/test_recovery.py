import re
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from store_manager import StoreManager


class TestRecovery(unittest.TestCase):
    """Run the OPA CLI against local stand-ins for MySQL and XtraBackup."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.destination = root / 'backups'
        self.destination.mkdir()
        mysql = root / 'mysql'
        mysql.write_text("""#!/bin/sh
case "$*" in
    *datadir*) dirname "$0" ;;
    *VERSION*) echo 8.0.35 ;;
esac
""")
        mysql.chmod(0o700)
        writer = root / 'xtrabackup'
        writer.write_text("""#!/bin/sh
set -e
case "$1" in
    --version) echo 'xtrabackup version 8.0.35-33'; exit 0 ;;
    --backup)
        target=${2#--target-dir=}
        mkdir "$target"
        echo data > "$target/data"
        ;;
    --prepare)
        if [ -f "$0.fail" ]; then exit 1; fi
        if [ -f "$0.wait" ]; then
            # Signal readiness to the test over the inherited stdin socket.
            printf R >&0
            read -r release
        fi
        ;;
    *) exit 2 ;;
esac
echo 'completed OK!'
""")
        writer.chmod(0o700)
        self.fail_writer = root / 'xtrabackup.fail'
        self.wait_writer = root / 'xtrabackup.wait'
        config = root / 'opa.conf'
        config.write_text(f"""[main]
backup_dir = "{self.destination}"
mysql_bin = "{mysql}"
xtrabackup_bin = "{writer}"
check_xtrabackup_version = false
prepare = true
versions = 1
""")
        self.command = [sys.executable, str(Path(__file__).resolve().parents[1] / '__main__.py'), '-c', str(config)]

    def run_opa(self):
        return subprocess.run(self.command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)

    def test_sigkill_leaves_writer_protected_until_exit(self):
        self.wait_writer.touch()
        control, child = socket.socketpair()
        with control, child, subprocess.Popen(self.command, stdin=child) as opa:
            child.close()
            control.settimeout(10)
            try:
                self.assertEqual(control.recv(1), b'R')
                active, = self.destination.glob('opa_*')
                opa.kill()
                self.assertEqual(opa.wait(timeout=5), -signal.SIGKILL)
                blocked = self.run_opa()
                self.assertNotEqual(blocked.returncode, 0)
                self.assertIn('Another backup is running', blocked.stderr)
                self.assertTrue((active / 'backup/data').exists())
                self.assertTrue((active / '.incomplete').exists())
            finally:
                if opa.poll() is None:
                    opa.kill()
            control.sendall(b'done\n')
            self.assertEqual(control.recv(1), b'')

        self.wait_writer.unlink()
        retry = self.run_opa()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn(f'Removed incomplete backup {active};', (self.destination / 'last.log').read_text())
        self.assertTrue((self.destination / 'last/info.json').exists())
        self.assertFalse((self.destination / 'last/.incomplete').exists())

    def test_failed_prepare_does_not_rotate_last_good_backup(self):
        # Exceed versions=1 so an unintended rotation would delete a good backup.
        older = self.destination / 'opa_20241231-010000'
        older.mkdir()
        (older / 'info.json').write_text('{}')
        previous = self.destination / 'opa_20250101-010000'
        previous.mkdir()
        (previous / 'info.json').write_text('{}')
        (self.destination / 'last').symlink_to(previous)
        self.fail_writer.touch()
        self.run_opa()
        marker, = self.destination.glob('opa_*/.incomplete')
        self.assertIn('prepare failed', (marker.parent / 'opa.log').read_text())
        self.assertTrue((self.destination / 'last').samefile(previous))
        self.assertTrue((older / 'info.json').exists())
        self.assertTrue((previous / 'info.json').exists())

    def test_multiple_orphans_logged_before_space_check(self):
        orphans = [self.destination / f'opa_2025010{day}-010000' for day in (1, 2)]
        for path in orphans:
            path.mkdir()
            (path / '.incomplete').touch()
            (path / 'backup.tar.gz').write_bytes(b'partial')
        result = self.run_opa()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.destination / 'last.log').read_text()
        before_check, separator, _ = log.partition('Backup will require')
        self.assertTrue(separator)
        for path in orphans:
            self.assertFalse(path.exists())
            self.assertRegex(before_check, rf'Removed incomplete backup {re.escape(str(path))}; reclaimed \d+ bytes')

    def test_cleanup_error_aborts_and_releases_lock_for_retry(self):
        orphan = self.destination / 'opa_20250101-010000'
        orphan.mkdir()
        (orphan / '.incomplete').touch()
        with patch('store_manager.shutil.rmtree', side_effect=PermissionError('denied')):
            with self.assertRaises(PermissionError):
                with StoreManager.open(self.destination):
                    self.fail('Backup started after cleanup failed')
        self.assertEqual(list(self.destination.glob('opa_*')), [orphan])
        with StoreManager.open(self.destination):
            self.assertFalse(orphan.exists())
