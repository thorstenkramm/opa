import fcntl
import os
import shutil
from contextlib import contextmanager
from datetime import datetime
import re
import json
from dataclasses import dataclass

from dir_info import get_dir_info, DirInfo
from utils import swap_file_for_link

DIR_PREFIX = 'opa'
INCOMPLETE = '.incomplete'


class BackupInProgressError(RuntimeError):
    pass


@dataclass
class BackupInfo():
    mysql_data_dir_bytes_used: int
    backup_bytes_used: int
    compression_ratio: float


class StoreManager:
    @classmethod
    @contextmanager
    def open(cls, backup_dir: str):
        """Lock the destination before inspecting or changing any backups."""
        with open(os.path.join(backup_dir, '.opa.lock'), 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise BackupInProgressError(f"Another backup is running in {backup_dir}") from e
            # Close rather than explicitly unlock: surviving writers inherit this descriptor.
            yield cls(backup_dir, lock.fileno())

    def __init__(self, backup_dir: str, lock_fd: int):
        self.backup_dir = backup_dir
        self.lock_fd = lock_fd
        self.link_type = 'hard'
        self.recovered = []
        for path in self._get_backup_dirs():
            marker = os.path.join(path, INCOMPLETE)
            if not os.path.isfile(marker) or os.path.islink(marker):
                continue
            if os.path.lexists(os.path.join(path, 'info.json')):
                continue
            before = shutil.disk_usage(backup_dir).free
            shutil.rmtree(path)
            reclaimed = max(0, shutil.disk_usage(backup_dir).free - before)
            self.recovered.append((path, reclaimed))

        # Get the directory of the previous backup
        try:
            previous_dir = self._get_backup_dirs()[-1]
            self.previous_dir = get_dir_info(previous_dir)
        except IndexError:
            # Return zero values, if previous backup directory does not exist.
            self.previous_dir = DirInfo("", 0, 0)

        # Create new backup directory with timestamp
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        current_dir = os.path.join(backup_dir, f"{DIR_PREFIX}_{timestamp}")

        # Never mark an existing backup, even on a timestamp collision.
        os.mkdir(current_dir, mode=0o755)
        with open(os.path.join(current_dir, INCOMPLETE), 'x'):
            pass
        self.current_dir = get_dir_info(current_dir)

    def mark_complete(self):
        os.unlink(os.path.join(self.current_dir.path, INCOMPLETE))

    def store_backup_info(self, mysql_data_dir_bytes_used: int):
        """
        Store information about the completed backup.
        Required for the next run to calculate the disk space needed based
        on the compression of the previous backup
        :param mysql_data_dir_bytes_used:
        :return:
        """
        # Refresh data usage of current dir
        self.current_dir = get_dir_info(self.current_dir.path)
        # Calculate the compression ratio
        backup_bytes_used = self.current_dir.bytes_used
        compression_ratio = (backup_bytes_used / mysql_data_dir_bytes_used
                             if mysql_data_dir_bytes_used != 0 else 0)
        backup_info = BackupInfo(
            mysql_data_dir_bytes_used=mysql_data_dir_bytes_used,
            backup_bytes_used=backup_bytes_used,
            compression_ratio=compression_ratio
        )
        backup_info_file = os.path.join(self.current_dir.path, 'info.json')
        with open(backup_info_file, "w") as f:
            f.write(json.dumps(backup_info.__dict__, indent=4))

    def link_to_last_dir(self):
        link_dst = os.path.join(self.backup_dir, 'last')
        log_dst = os.path.join(self.backup_dir, 'last.log')
        # Handle removal properly whether it's a file, directory, or symlink
        if os.path.islink(link_dst):
            os.unlink(link_dst)
        elif os.path.isdir(link_dst):
            shutil.rmtree(link_dst)
        elif os.path.exists(link_dst):
            os.remove(link_dst)
        os.symlink(self.current_dir.path, link_dst, target_is_directory=True)
        log_src = os.path.join(self.current_dir.path, 'opa.log')
        if os.path.exists(log_dst) or os.path.islink(log_dst):
            os.unlink(log_dst)
        os.symlink(log_src, log_dst, target_is_directory=False)

    def remove_skipped(self):
        """
        Remove a folder if the backup has been skipped entirely.
        :return:
        """
        log_file = os.path.join(self.current_dir.path, 'opa.log')
        os.rename(log_file, os.path.join(self.backup_dir, 'last.log'))
        shutil.rmtree(self.current_dir.path)

    def get_backup_info(self) -> BackupInfo:
        try:
            with open(os.path.join(self.previous_dir.path, 'info.json')) as f:
                info_dict = json.load(f)
                # Create and return a dataclass instance from the dictionary

                return BackupInfo(**info_dict)
        except FileNotFoundError:
            return BackupInfo(0, 0, 0.5)

    def get_database_backup_time(self, database: str) -> datetime:
        try:
            timestamp_file = os.path.join(self.previous_dir.path, database + '.timestamp')
            with open(timestamp_file, "r") as f:
                return datetime.fromisoformat(f.read().strip())
        except FileNotFoundError:
            return datetime(1900, 1, 1, 0, 0, 0)

    def store_database_backup_time(self, database: str):
        timestamp_file = os.path.join(self.current_dir.path, database + '.timestamp')
        with open(timestamp_file, "w+") as f:
            f.write(datetime.now().isoformat())

    def cleanup_before(self, versions: int) -> list[str]:
        return self._cleanup(versions - 1)

    def cleanup_after(self, versions: int) -> list[str]:
        return self._cleanup(versions)

    def get_previous_database_backup_time(self, database: str) -> datetime:
        return self.get_database_backup_time(database)

    def reuse_previous_backup(self, database: str):
        """
        Move the previous backup of a database to the current directory.
        Replace the previous backup of a database by a symbolic link to the current backup
        :param database:
        :return:
        """
        for suffix in ['.sql.gz', '.timestamp']:
            previous_file = os.path.join(self.previous_dir.path, database + suffix)
            current_file = os.path.join(self.current_dir.path, database + suffix)
            swap_file_for_link(previous_file, current_file, self.link_type)

    def _get_backup_dirs(self):
        """
        Returns a list of sub directories in backup_dir, oldest first
        :return:
        """
        pattern = re.compile(DIR_PREFIX + r'_[0-9]{8}-[0-9]{6}')
        with os.scandir(self.backup_dir) as entries:
            return sorted(entry.path for entry in entries
                          if pattern.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False))

    def _cleanup(self, versions: int) -> list[str]:
        backup_dirs = [path for path in self._get_backup_dirs()
                       if not os.path.lexists(os.path.join(path, INCOMPLETE))]
        removed = []

        # Remove oldest directories if we have more than the specified versions
        if len(backup_dirs) > versions:
            # Calculate how many directories need to be removed
            num_to_remove = len(backup_dirs) - versions
            # Get the directories to remove (oldest ones first)
            dirs_to_remove = backup_dirs[:num_to_remove]

            # Remove each directory
            for old_dir in dirs_to_remove:
                shutil.rmtree(old_dir)
                removed.append(old_dir)

        return removed
