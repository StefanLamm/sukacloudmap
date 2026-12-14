"""SQLite cloning rules for test installations. Real backups retain every row."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3

from scripts.backup_sqlite import backup


def clear_copied_map_profiles(db):
    """Only for a newly created copy. Its source's file key must never travel with it."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='map_profiles'").fetchone():
        db.execute('PRAGMA secure_delete=ON')
        db.execute('DELETE FROM map_profiles')


def disposable_copy(source, destination):
    """Clone without inheriting a workspace's selected vendor or key material."""
    proof = backup(source, destination)
    with closing(sqlite3.connect(destination)) as db:
        with db:
            clear_copied_map_profiles(db)
    with Path(destination).open('rb') as stream:
        proof['sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return proof
